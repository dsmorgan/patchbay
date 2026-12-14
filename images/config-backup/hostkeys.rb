#!/usr/bin/env ruby
# frozen_string_literal: true

# patchbay-config-backup: records each device's SSH host key (#425), so that
# Oxidized can check it. runit runs it beside Oxidized
# (/etc/service/patchbay-hostkeys), started as root like the watcher, but
# each pass works as the engine's user (see below); the entrypoint runs one
# pass (`--once`) while it waits for a device.
#
# Oxidized 0.38.1 checks host keys or doesn't (`input: ssh: secure:`), with
# nothing like trust on first use, so this fills known_hosts itself. It acts
# only on a device list that patchbay wrote (its first line is the mark):
#
# - It asks each device of router.db that has no recorded key for its host
#   key, with a key exchange of Oxidized's own SSH library (net-ssh) and its
#   algorithms, legacy ones included, that sends no login (`fetch`), and
#   records the key in hostkeys/known_hosts. A device that doesn't answer,
#   or whose algorithms the library doesn't share, is asked again after
#   RETRY seconds, and stays out of Oxidized's list until then.
# - It copies the line of each device with a recorded key into
#   hostkeys/router.db, the list that patchbay's config has Oxidized read.
#   A device without a key stays out of it, so its login goes nowhere. One
#   whose key changed stays in, and Oxidized refuses the key it presents,
#   before it sends the login; the run hook records that error.
# - It reads the requests that patchbay writes to forget a device's key
#   (host-key-forget-*.json in its own requests volume,
#   requests-config-backup, which it mounts read-only and which holds
#   nothing else; src/patchbay/host_keys.py has their format), removes the
#   keys recorded for that address that the request names by fingerprint,
#   and asks the device again after RETRY seconds, so the watcher sees the
#   device leave Oxidized's list and come back, and Oxidized backs it up at
#   once. A request names the keys it forgets, so one read again (say, after
#   state.json is lost) removes nothing that the engine recorded since.
# - It says how each device stands in hostkeys/state.json, which patchbay
#   reads.
#
# The folder hostkeys/ is the engine's user's, mode 2750, so patchbay's
# group reads known_hosts and state.json (mode 0640). Its copy of the list
# holds the logins, so it is mode 0400: only the engine's user reads it.
# Each file is written whole to a temporary file, then renamed, and only
# when it changes.
#
# patchbay's group can write in the engine's folder, so it could put a
# symlink where this looks. Each pass runs in a child process that reads
# patchbay's requests as root (they are patchbay's user's, mode 0600), then
# drops to the engine's user for good, with no capability left, before it
# touches the engine's folder (`drop`). It takes hostkeys/ only as a real
# folder of the engine's user (lstat), works from inside it, so a folder
# swapped in later changes nothing, and opens every file with O_NOFOLLOW:
# a symlink is refused, with nothing read or written through it. It never writes a login into a log line, never writes
# router.db or the config, and sends nothing over the network but the key
# exchanges of `fetch`.

require 'base64'
require 'digest'
require 'etc'
require 'ipaddr'
require 'json'

class PatchbayHostKeys
  MARK = '# patchbay: managed file, format 1'
  TYPES = %w[ssh-ed25519 ecdsa-sha2-nistp256 ecdsa-sha2-nistp384 ecdsa-sha2-nistp521 ssh-rsa].freeze
  # what patchbay's settings take: an IPv4 or IPv6 address
  ADDRESS = /\A[0-9A-Fa-f:][0-9A-Fa-f.:]{0,44}\z/
  NONCE = /\A\h{32}\z/
  FORGET = /\Ahost-key-forget-\h{16}\.json\z/
  FINGERPRINT = %r{\ASHA256:[A-Za-z0-9+/]{43}\z}
  REQUEST_MAX = 4096
  RETRY = 60          # seconds before a device without a key is asked again
  EVERY = 10          # seconds between passes
  BATCH = 64          # devices asked at once
  SCAN_MAX = 128      # devices asked in one pass, so a pass ends within a minute

  def initialize(dir:, requests:, keyscan:, mounts: '/proc/self/mountinfo')
    @dir = dir
    @requests = requests
    @keyscan = keyscan
    @mounts = mounts
    @list = File.join(dir, 'router.db')
    @keys_dir = File.join(dir, 'hostkeys')
    # names inside hostkeys/, once a pass works from inside it (`enter`)
    @known = 'known_hosts'
    @keyed = 'router.db'
    @state = 'state.json'
  end

  class Refused < StandardError; end

  # Become the engine's user for good: its groups, then its gids, then its
  # uids, so nothing of root is left to follow a symlink with. Not root (as
  # in the tests): nothing to drop.
  def drop
    return unless Process.uid.zero? || Process.euid.zero?

    pw = Etc.getpwnam('oxidized')
    Process.groups = [pw.gid]
    Process::Sys.setresgid(pw.gid, pw.gid, pw.gid)
    Process::Sys.setresuid(pw.uid, pw.uid, pw.uid)
    return if [Process.uid, Process.euid, Process.gid, Process.egid] == [pw.uid, pw.uid, pw.gid, pw.gid]

    raise Refused, "couldn't become the engine's user"
  rescue ArgumentError
    raise Refused, "the image has no user oxidized"
  end

  # a regular file's text, read with O_NOFOLLOW: nil when it is missing,
  # and Refused when it is a symlink or not a regular file
  def read_file(path, max, own: false)
    File.open(path, File::RDONLY | File::NOFOLLOW | File::NONBLOCK) do |f|
      st = f.stat
      raise Refused, "#{path} isn't a regular file" unless st.file?
      raise Refused, "#{path} isn't the engine's user's" if own && st.uid != Process.euid

      f.read(max).to_s
    end
  rescue Errno::ENOENT
    nil
  rescue Errno::ELOOP, Errno::EMLINK
    raise Refused, "#{path} is a symlink"
  end

  def say(text)
    $stdout.puts "patchbay-config-backup: #{text}"
    $stdout.flush
  end

  # an address as Oxidized connects to it, and as known_hosts names it
  def host(address)
    IPAddr.new(address).to_s
  rescue IPAddr::Error, ArgumentError
    address.downcase
  end

  LIST_MAX = 16 * 1024 * 1024

  def owned?(path)
    text = read_file(path, LIST_MAX)
    !text.nil? && text.lines.first&.chomp == MARK
  rescue SystemCallError
    false
  rescue Refused => e
    say "host keys: #{e.message}"
    false
  end

  # [[name, address, line]] for each device line of patchbay's list
  def devices
    read_file(@list, LIST_MAX).to_s.split("\n").map do |line|
      next if line.strip.empty? || line.lstrip.start_with?('#')

      fields = line.split("\t", -1)
      next unless fields.size >= 5 && !fields[0].empty? && fields[1].match?(ADDRESS)

      [fields[0], fields[1], line]
    end.compact
  end

  # a known_hosts line's key, as `ssh-keygen -l` prints it
  def fingerprint(line)
    "SHA256:#{Base64.strict_encode64(Digest::SHA256.digest(Base64.strict_decode64(line.split[2].to_s))).delete('=')}"
  rescue ArgumentError
    nil
  end

  def hosts_of(line)
    line.split(/\s+/, 2).first.to_s.split(',')
  end

  def known_lines
    read_file(@known, LIST_MAX, own: true).to_s.split("\n").reject { |l| l.strip.empty? }
  end

  def index(lines)
    lines.each_with_object({}) do |line, out|
      next if line.start_with?('#', '@', '|')

      hosts_of(line).each { |h| (out[h] ||= []) << line }
    end
  end

  def load_state
    doc = JSON.parse(read_file(@state, 1_000_001, own: true).to_s)
    doc.is_a?(Hash) && doc['format'] == 1 ? doc : {}
  rescue SystemCallError, JSON::ParserError, TypeError
    {}
  end

  # the requests volume is mounted here: the stack file of this release
  # mounts it read-only, an older one doesn't
  def requests_mounted?
    File.readlines(@mounts).any? { |l| l.split(' ')[4] == @requests }
  rescue SystemCallError
    false
  end

  # patchbay's requests, read as root, each with O_NOFOLLOW: one that is a
  # symlink, or isn't a regular file, is skipped
  def requests
    return [] unless File.directory?(@requests)

    Dir.children(@requests).grep(FORGET).sort.map do |name|
      text = read_file(File.join(@requests, name), REQUEST_MAX + 1)
      next if text.nil? || text.bytesize > REQUEST_MAX

      doc = JSON.parse(text)
      next unless doc.is_a?(Hash) && doc['format'] == 1 && doc['forget'] == 'host-key'
      next unless doc['nonce'].is_a?(String) && doc['nonce'].match?(NONCE)
      next unless doc['name'].is_a?(String) && doc['address'].is_a?(String) && doc['address'].match?(ADDRESS)
      next unless doc['keys'].is_a?(Array) && !doc['keys'].empty? &&
                  doc['keys'].all? { |k| k.is_a?(String) && k.match?(FINGERPRINT) }

      doc
    rescue SystemCallError, JSON::ParserError, Refused
      nil
    end.compact
  end

  # the keys of a key blob: its type string must be the line's type
  def valid_key?(type, b64)
    return false unless TYPES.include?(type)

    blob = Base64.strict_decode64(b64)
    len = blob.byteslice(0, 4)&.unpack1('N')
    len && blob.byteslice(4, len) == type
  rescue ArgumentError
    false
  end

  # What a device's host key check needs from one connection: the key that
  # it presented. The session goes on to check the key's signature, then
  # closes before anything is sent in it: no login, no command.
  class Capture
    attr_reader :type, :blob

    def verify(args)
      @type = args[:key].ssh_type
      @blob = args[:key_blob] || args[:key].to_blob
      true
    end

    def verify_signature
      yield
    end
  end

  # One device's host key, as a known_hosts line, from a key exchange with
  # Oxidized's own SSH library and its settings (every algorithm it has,
  # older ones included, such as diffie-hellman-group1-sha1, aes256-cbc, and
  # an ssh-rsa key), so that any device that Oxidized can reach gets a key,
  # of the type that Oxidized then prefers. Nil when the exchange fails.
  def fetch(address)
    cap = Capture.new
    Timeout.timeout(20) do
      session = Net::SSH::Transport::Session.new(
        address, port: 22, timeout: 10, verify_host_key: cap, append_all_supported_algorithms: true,
                 logger: Logger.new(File::NULL)
      )
      session.close
    end
    cap.type && "#{host(address)} #{cap.type} #{Base64.strict_encode64(cap.blob)}"
  rescue StandardError, Timeout::Error
    nil
  end

  # known_hosts lines for these addresses: from `fetch`, several at a time,
  # or from a program that prints ssh-keyscan's lines (the tests' stand-in)
  def scan(addresses)
    found = []
    addresses.each_slice(BATCH) do |batch|
      lines = if @keyscan
                IO.popen([@keyscan, '--', *batch], err: File::NULL, &:read).to_s.lines
              else
                require 'logger'
                require 'net/ssh'
                require 'timeout'
                batch.map { |a| Thread.new { fetch(a) } }.map(&:value).compact
              end
      wanted = batch.map { |a| host(a) }
      lines.each do |line|
        name, type, b64 = line.split
        next unless name && wanted.include?(host(name)) && valid_key?(type, b64.to_s)

        found << "#{host(name)} #{type} #{b64}"
      end
    end
    found.uniq
  rescue SystemCallError => e
    say "couldn't read host keys (#{e.class.name.split('::').last})"
    []
  end

  # inside hostkeys/: a new temporary file (O_EXCL, so no symlink is
  # followed), then a rename over the name, which replaces a symlink itself
  def write(path, text, mode)
    return false if (read_file(path, text.bytesize + 1, own: true) rescue nil) == text

    tmp = "#{path}.tmp.#{Process.pid}"
    File.open(tmp, File::WRONLY | File::CREAT | File::EXCL | File::NOFOLLOW, mode) do |f|
      f.chmod(mode)
      f.write(text)
      f.flush
      f.fsync
    end
    File.rename(tmp, path)
    true
  rescue SystemCallError
    begin
      File.unlink(tmp) if tmp
    rescue SystemCallError
      nil
    end
    raise
  end

  # Work from inside hostkeys/, the engine's user's own folder, mode 2750,
  # made here when it's missing (create). lstat first, so a symlink in its
  # place is refused, then the folder entered is checked to be that one.
  def enter(create: true)
    st = begin
      File.lstat(@keys_dir)
    rescue Errno::ENOENT
      raise unless create

      Dir.mkdir(@keys_dir, 0o750)
      File.lstat(@keys_dir)
    end
    raise Refused, "#{@keys_dir} isn't a folder" unless st.directory?
    raise Refused, "#{@keys_dir} isn't the engine's user's" unless st.uid == Process.euid

    Dir.chdir(@keys_dir)
    here = File.lstat('.')
    raise Refused, "#{@keys_dir} changed while it was opened" unless [here.dev, here.ino] == [st.dev, st.ino]

    File.chmod(0o2750, '.') if here.mode & 0o7777 != 0o2750
    Dir.children('.').grep(/\.tmp\.\d+\z/).each { |n| File.unlink(n) }
  end

  # One pass, as the engine's user (see `drop`): `asked` holds patchbay's
  # requests, read before, as root, when the volume is `mounted`.
  def pass(now, mounted, asked)
    unless owned?(@list)
      # its copy of a list that is gone, or no longer patchbay's, holds logins
      # that patchbay no longer lists
      begin
        enter(create: false)
        File.unlink(@keyed)
        say "removed #{File.join(@keys_dir, @keyed)}: #{@list} isn't patchbay's"
      rescue Errno::ENOENT
        nil
      end
      return
    end
    enter
    listed = devices
    lines = known_lines
    state = load_state
    seen = state['devices'].is_a?(Hash) ? state['devices'] : {}
    forgotten = state['forgotten'].is_a?(Hash) ? state['forgotten'] : {}
    tried = {}
    seen.each do |name, info|
      next unless info.is_a?(Hash) && info['tried'].is_a?(Integer) && info['address'].is_a?(String)

      tried[[name, info['address']]] = info['tried']
    end

    if mounted
      asked.each do |req|
        next if forgotten.key?(req['nonce'])

        h = host(req['address'])
        forgotten[req['nonce']] = { 'name' => req['name'], 'at' => now }
        gone = lines.select { |l| hosts_of(l).include?(h) && req['keys'].include?(fingerprint(l)) }
        next if gone.empty?

        lines -= gone
        listed.each { |n, a, _| tried[[n, a]] = now if host(a) == h }
        say "forgot the SSH host key of #{req['name']} at #{h}, as patchbay asked"
      end
      # a request stays until patchbay writes another for the device
      keep = asked.map { |r| r['nonce'] }
      forgotten.select! { |nonce, _| keep.include?(nonce) }
    end

    # first what changes without a scan, which can take a while: a device
    # or a login that patchbay removed leaves Oxidized's list at once, and a
    # forgotten key goes at once
    save(listed, lines, seen, tried, forgotten, mounted, now)
    keys = index(lines)
    due = listed.reject { |n, a, _| keys.key?(host(a)) }
                .select { |n, a, _| (t = tried[[n, a]]).nil? || now - t >= RETRY }
                .first(SCAN_MAX)
    return if due.empty?

    got = scan(due.map { |_, a, _| a }.uniq)
    lines.concat(got)
    due.each { |n, a, _| tried[[n, a]] = now }
    got.map { |l| hosts_of(l).first }.uniq.each do |h|
      names = listed.select { |_, a, _| host(a) == h }.map(&:first)
      say "recorded the SSH host key of #{names.join(', ')} at #{h}"
    end
    # the list as patchbay has it now, not as it was before the scan
    listed = devices if owned?(@list)
    save(listed, lines, seen, tried, forgotten, mounted, now)
  end

  def save(listed, lines, seen, tried, forgotten, mounted, now)
    keys = index(lines)
    since = {}
    seen.each do |name, info|
      since[[name, info['address']]] = info['since'] if info.is_a?(Hash) && info['since'].is_a?(Integer)
    end
    devices_state = {}
    listed.each do |name, address, _|
      has = keys.key?(host(address))
      entry = { 'address' => address, 'state' => has ? 'recorded' : 'waiting' }
      prior = seen[name].is_a?(Hash) && seen[name]['state'] == 'recorded' && seen[name]['address'] == address
      entry['since'] = (prior && since[[name, address]]) || now if has
      entry['tried'] = tried[[name, address]] if tried[[name, address]]
      devices_state[name] = entry
    end

    write(@known, lines.map { |l| "#{l}\n" }.join, 0o640)
    keyed = listed.select { |_, a, _| keys.key?(host(a)) }
    head = "#{MARK}\n# The config backup engine writes this copy of router.db: the devices whose SSH\n" \
           "# host key it has recorded. Oxidized reads it.\n"
    write(@keyed, head + keyed.map { |_, _, l| "#{l}\n" }.join, 0o400)
    doc = { 'format' => 1, 'requests' => mounted, 'devices' => devices_state, 'forgotten' => forgotten }
    write(@state, "#{JSON.pretty_generate(doc)}\n", 0o640)
  end

  # each pass in a child process: patchbay's requests as root, then the
  # rest as the engine's user, for good
  def one_pass
    mounted = requests_mounted?
    asked = mounted ? requests : []
    drop
    pass(Time.now.to_i, mounted, asked)
  end

  def run(once)
    unless @keyscan     # the key exchange's library, loaded once, before any fork
      require 'logger'
      require 'net/ssh'
      require 'timeout'
    end
    %w[TERM INT].each do |sig|
      trap(sig) do
        begin
          Process.kill('TERM', @child) if @child
        rescue SystemCallError
          nil
        end
        exit 0
      end
    end
    loop do
      @child = fork do
        %w[TERM INT].each { |sig| trap(sig, 'DEFAULT') }
        begin
          one_pass
          exit!(0)
        rescue Refused => e
          say "host keys: #{e.message}"
        rescue SystemCallError, IOError => e
          say "host keys: #{e.class.name.split('::').last}: #{e.message.split(' @ ').first}"
        end
        exit!(1)
      end
      Process.wait(@child)
      @child = nil
      break if once

      sleep EVERY
    end
  end
end

if $PROGRAM_NAME == __FILE__
  args = ARGV.dup
  opt = ->(flag, default) { (i = args.index(flag)) ? args[i + 1] : default }
  PatchbayHostKeys.new(dir: opt.call('--dir', '/home/oxidized/.config/oxidized'),
                       requests: opt.call('--requests', '/run/patchbay/requests-config-backup'),
                       keyscan: opt.call('--keyscan', nil),
                       mounts: opt.call('--mounts', '/proc/self/mountinfo'))
                  .run(args.include?('--once'))
end
