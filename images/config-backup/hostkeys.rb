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
#   records the key in hostkeys/known_hosts. The exchange puts first the
#   algorithms that patchbay's config gives the device's model (#448), under
#   `models:` (`ssh_settings`), as Oxidized does when it connects, so the
#   device presents the key of the type that Oxidized then asks for. A device that doesn't answer,
#   or whose algorithms the library doesn't share, is asked again after
#   RETRY seconds, and stays out of Oxidized's list until then.
# - It copies the line of each device with a recorded key into
#   hostkeys/router.db, the list that patchbay's config has Oxidized read.
#   A device without a key stays out of it, so its login goes nowhere. One
#   whose key changed stays in, and Oxidized refuses the key it presents,
#   before it sends the login; the run hook records that error.
# - It copies only a device whose model Oxidized has: one on the image's
#   list (models.rb), or a plain file model/<name>.rb in the engine's folder
#   that Oxidized's loader accepts (`known_models`), but not a model, or an
#   alias of one, whose file in that folder fails to load: Oxidized loads
#   that file first, and stops. For any other model,
#   Oxidized would log the whole node, its password and enable password
#   included (lib/oxidized/nodes.rb, `rescue ModelNotFound`), at each start
#   and each reload. Such a device stays out, unasked for its key, as
#   unknown_model in state.json, which names the models too, so that
#   patchbay and devices.sh (`usable_here`) can tell.
# - It reads the requests that patchbay writes to forget a device's key
#   (host-key-forget-*.json in its own requests volume,
#   requests-config-backup, which it mounts read-only and which holds
#   nothing else; src/patchbay/host_keys.py has their format), removes the
#   keys recorded for that address that the request names by fingerprint,
#   and asks the device again after RETRY seconds, so the watcher sees the
#   device leave Oxidized's list and come back, and Oxidized backs it up at
#   once. A request names the keys it forgets, so one read again (say, after
#   state.json is lost) removes nothing that the engine recorded since.
# - A request may also name the key to record next (`expect`, #460): the
#   fingerprint that the operator saw, such as the one that Oxidized's
#   refusal named. Then the engine records a key for that address only when
#   its fingerprint is that one. It asks first for a key of the type that it
#   forgot, as Oxidized does for a key on file, then for each other type
#   (`fetch_expected`). Another key is declined:
#   the device stays out of Oxidized's list, and state.json names the key
#   it presented (`refused`) and the one expected. A request without
#   `expect` leaves the first key trusted, as before. Only the request of
#   the device that patchbay lists at that address counts, never one left
#   behind by a device that was removed or moved. A request with `expect` may
#   name no key to forget (`keys` empty): it then only sets what to record.
#   The engine of an earlier release ignores `expect`, and skips a request
#   with no keys.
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
require 'io/wait'
require 'ipaddr'
require 'json'
require 'rbconfig'
require 'yaml'

class PatchbayHostKeys
  MARK = '# patchbay: managed file, format 1'
  TYPES = %w[ssh-ed25519 ecdsa-sha2-nistp256 ecdsa-sha2-nistp384 ecdsa-sha2-nistp521 ssh-rsa].freeze
  # what patchbay's settings take: an IPv4 or IPv6 address
  ADDRESS = /\A[0-9A-Fa-f:][0-9A-Fa-f.:]{0,44}\z/
  NONCE = /\A\h{32}\z/
  FORGET = /\Ahost-key-forget-\h{16}\.json\z/
  FINGERPRINT = %r{\ASHA256:[A-Za-z0-9+/]{43}\z}
  REQUEST_MAX = 4096
  MODEL = /\A[a-z0-9_]{1,40}\z/   # a model's name, as Oxidized's files and patchbay's settings have it
  # a device's name, as patchbay's settings take it: a hostname or an address
  NAME = /\A[A-Za-z0-9_:][A-Za-z0-9_.:-]{0,252}\z/
  MODELS_MAX = 65_536
  LOCAL_MODELS_MAX = 1000         # the engine folder's own models that one pass reads
  LOCAL_MODEL = /\A[a-z0-9_]{1,40}\.rb\z/n
  CHECK_LIMIT = 10    # seconds that Oxidized's loader may take for one of the engine folder's models
  CHECK_MAX = 60      # ...and for all of them
  # The SSH algorithms that patchbay's settings take (#448), by Oxidized's
  # variable: src/patchbay/settings_store.py has the same lists, and the
  # image's build checks that its net-ssh has each name. A variable with any
  # other name is left out whole, as patchbay never writes one.
  SSH_ALGORITHMS = {
    'ssh_kex' => %w[curve25519-sha256 curve25519-sha256@libssh.org ecdh-sha2-nistp521
                    ecdh-sha2-nistp384 ecdh-sha2-nistp256 diffie-hellman-group-exchange-sha256
                    diffie-hellman-group14-sha256 diffie-hellman-group14-sha1
                    diffie-hellman-group-exchange-sha1 diffie-hellman-group1-sha1].freeze,
    'ssh_encryption' => %w[chacha20-poly1305@openssh.com aes256-gcm@openssh.com
                           aes128-gcm@openssh.com aes256-ctr aes192-ctr aes128-ctr
                           aes256-cbc aes192-cbc aes128-cbc 3des-cbc].freeze,
    'ssh_hmac' => %w[hmac-sha2-512-etm@openssh.com hmac-sha2-256-etm@openssh.com
                     hmac-sha1-etm@openssh.com hmac-sha2-512 hmac-sha2-256 hmac-sha1
                     hmac-sha1-96 hmac-md5].freeze,
    'ssh_host_key' => %w[ssh-ed25519 ecdsa-sha2-nistp521 ecdsa-sha2-nistp384
                         ecdsa-sha2-nistp256 rsa-sha2-512 rsa-sha2-256 ssh-rsa].freeze
  }.freeze
  # net-ssh's option for each variable, as Oxidized's SSH input passes it
  # (lib/oxidized/input/sshbase.rb, `make_ssh_opts`)
  SSH_OPTIONS = { 'ssh_kex' => :kex, 'ssh_encryption' => :encryption, 'ssh_hmac' => :hmac,
                  'ssh_host_key' => :host_key }.freeze
  CONFIG_MAX = 1_000_000
  RETRY = 60          # seconds before a device without a key is asked again
  FETCH_MAX = 20      # seconds for one key exchange
  EXPECT_MAX = 20     # ...and for all the other key types of a device that expects one (#460)
  EVERY = 10          # seconds between passes
  BATCH = 64          # devices asked at once
  # devices asked in one pass: BATCH at once, each within FETCH_MAX seconds,
  # or FETCH_MAX + EXPECT_MAX for one that expects a key, so a pass ends
  # within 40 seconds, or 80 when some device expects a key
  SCAN_MAX = 128

  def initialize(dir:, requests:, keyscan:, mounts: '/proc/self/mountinfo',
                 models: '/usr/local/lib/patchbay/models',
                 aliases: '/usr/local/lib/patchbay/model_aliases',
                 classes: '/usr/local/lib/patchbay/model_classes',
                 checker: '/usr/local/lib/patchbay/models.rb', check_limit: CHECK_LIMIT)
    @dir = dir
    @aliases = aliases
    @classes = classes
    @checker = checker
    @check_limit = check_limit
    @requests = requests
    @keyscan = keyscan
    @mounts = mounts
    @models = models
    @local_models = File.join(dir, 'model')
    @list = File.join(dir, 'router.db')
    @config = File.join(dir, 'config')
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

  # [[name, address, model, line]] for each device line of patchbay's list
  def devices
    read_file(@list, LIST_MAX).to_s.split("\n").map do |line|
      next if line.strip.empty? || line.lstrip.start_with?('#')

      fields = line.split("\t", -1)
      next unless fields.size >= 5 && fields[0].match?(NAME) && fields[1].match?(ADDRESS)

      [fields[0], fields[1], fields[2], line]
    end.compact
  end

  # The models that this Oxidized has: the image's list, which models.rb
  # made with Oxidized's own loader, and each model of the engine's own
  # folder that the loader accepts (`check_models`). A file there that the
  # loader doesn't accept, such as model/foo.rb without a class Foo, makes
  # Oxidized fall back to the gem's models, find none, and log the node.
  # A file that overrides a model on the image's list is asked about too:
  # when it fails to load, Oxidized stops, and when it leaves the model to
  # the gem's file but keeps that file from defining it, Oxidized has no
  # such model. Either way, that model and its aliases no longer count
  # (`with_local`). A file named after an alias is never
  # loaded: the CSV source maps the alias to its model first.
  # The loader's answer is kept in state.json (local_models) until a file
  # there, the image's list, or models.rb changes. An answer with a file
  # that took too long, or no answer, is asked for again after RETRY
  # seconds (`at`).
  def known_models(state, now)
    listed = read_file(@models, MODELS_MAX).to_s.split("\n").select { |m| m.match?(MODEL) }.uniq.sort
    @local_files = local_models
    @alias_of = aliases
    @class_of = classes
    @local_ok = []
    @checked = nil
    asked = @local_files - @alias_of.keys
    @refused = asked + (@linked - @alias_of.keys)
    return with_local(listed, []) if asked.empty?

    sig = signature(asked, listed)
    return with_local(listed, []) if sig.empty?

    was = state['local_models'].is_a?(Hash) ? state['local_models'] : {}
    if was['sig'] == sig && (!was['at'].is_a?(Integer) || now - was['at'] < RETRY)
      @checked = was
      got = was['models'].is_a?(Array) ? was['models'] : []
      return with_local(listed, got.select { |m| m.is_a?(String) && asked.include?(m) })
    end

    again = was['sig'] == sig     # said already
    got, slow = check_models(asked, listed)
    if got.nil?
      say "couldn't ask Oxidized's loader about the engine's own models (#{asked.join(', ')}): " \
          "devices with them stay out of Oxidized's list" unless again
      @checked = { 'sig' => sig, 'at' => now }
      return with_local(listed, [])
    end
    @checked = { 'sig' => sig, 'models' => got }
    unless slow.empty?
      @checked['at'] = now
      say "Oxidized's loader took over #{@check_limit} seconds for " \
          "#{slow.map { |m| "model/#{m}.rb" }.join(', ')}: devices with it stay out of " \
          "Oxidized's list, and the engine asks again in a minute" unless again
    end
    with_local(listed, got)
  end

  # The image's models and the engine folder's own: GOT, the files there
  # that the loader takes, count; a model whose file it doesn't take
  # (@refused) doesn't, nor an alias of it, even when the image has it.
  def with_local(listed, got)
    @local_ok = got
    @refused -= got
    gone = @refused + @alias_of.select { |_, to| @refused.include?(to) }.keys
    ((listed - gone) + got).uniq.sort
  end

  # whether the engine's folder has model/<m>.rb, which Oxidized loads for
  # M: not for an alias, which it maps to its model first
  def model_file?(model)
    (@local_files.include?(model) || @linked.include?(model)) && !@alias_of.key?(model)
  end

  # Oxidized's default model_map, as the image lists it: alias => model
  def aliases
    read_file(@aliases, MODELS_MAX).to_s.split("\n").map(&:split)
                                   .select { |pair| pair.size == 2 && pair.all? { |m| m.match?(MODEL) } }.to_h
  rescue Refused
    {}
  end

  # The models whose Oxidized class has another model's name, as the image
  # lists them (models.rb --classes): model => that name. Oxidized reads a
  # model's settings under its class's name (lib/oxidized/config/vars.rb),
  # so an iosxe device, whose class is IOS, has the settings of ios.
  def classes
    read_file(@classes, MODELS_MAX).to_s.split("\n").map(&:split)
                                   .select { |pair| pair.size == 2 && pair.all? { |m| m.match?(MODEL) } }.to_h
  rescue Refused
    {}
  end

  # The name that Oxidized reads a device's settings under, for its model
  # in router.db: an alias's model, then that model's class, unless the
  # engine's folder has a file for the model that the loader takes, whose
  # class has the file's name (the loader takes only a class named like the
  # file; a constant that names another class there is read as the file's).
  def settings_name(model)
    to = @alias_of.fetch(model, model)
    return to if (@local_ok || []).include?(to)

    (@class_of || {}).fetch(to, to)
  end

  # every model whose settings Oxidized reads under another name, for
  # state.json: patchbay's Settings says so beside the model's algorithms
  def settings_names(models)
    (models + (@class_of || {}).keys).uniq.sort.each_with_object({}) do |m, out|
      to = settings_name(m)
      out[m] = to unless to == m
    end
  end

  # The SSH algorithms of each model in patchbay's config (#448), by the
  # name Oxidized reads them under: { 'ios' => { kex: [...], ... } }. Only
  # from a config that patchbay wrote, read with YAML's safe loader (no
  # object, no alias), and only names from SSH_ALGORITHMS: a variable with
  # any other name is left out whole, and said once. A config that can't
  # be read gives none, so the exchange offers net-ssh's own order.
  def ssh_settings
    text = read_file(@config, CONFIG_MAX + 1)
    return {} if text.nil? || text.bytesize > CONFIG_MAX || text.lines.first&.chomp != MARK

    doc = YAML.safe_load(text, permitted_classes: [], permitted_symbols: [], aliases: false)
    models = doc.is_a?(Hash) ? doc['models'] : nil
    return {} unless models.is_a?(Hash)

    models.each_with_object({}) do |(model, cfg), out|
      next unless model.is_a?(String) && model.match?(MODEL) && cfg.is_a?(Hash) && cfg['vars'].is_a?(Hash)

      opts = {}
      cfg['vars'].each do |var, value|
        next unless SSH_ALGORITHMS.key?(var)

        names = value.is_a?(String) ? value.split(/,\s*/) : []
        if names.empty? || names.uniq.size != names.size || !(names - SSH_ALGORITHMS[var]).empty?
          said = (@said_ssh ||= [])
          unless said.include?([model, var])
            said << [model, var]
            say "left #{var} of model #{model} out of the host key scan: it isn't one that patchbay writes"
          end
          next
        end
        opts[SSH_OPTIONS[var]] = names
      end
      out[model] = opts unless opts.empty?
    end
  rescue Psych::Exception, Refused, SystemCallError, EncodingError
    {}
  end

  # the plain files model/<name>.rb of the engine's folder (a real folder),
  # by name. A name is matched as bytes: one that isn't UTF-8 is no model.
  # @linked names the others (a symlink, a FIFO): never counted, and
  # Oxidized's loader, which follows a link, would load one first for an
  # image's model too
  def local_models
    @linked = []
    return [] unless File.lstat(@local_models).directory?

    named = ->(f) { f.b.delete_suffix('.rb').force_encoding(Encoding::UTF_8) }
    plain, other = Dir.children(@local_models).select { |f| f.b.match?(LOCAL_MODEL) }.sort
                      .first(LOCAL_MODELS_MAX)
                      .partition { |f| File.lstat(File.join(@local_models, f)).file? }
    @linked = other.map(&named)
    plain.map(&named)
  rescue SystemCallError
    []
  end

  # what the loader's answer depends on: each file, the image's list, and
  # models.rb, which an image of another Oxidized replaces
  def signature(names, listed)
    parts = names.map do |n|
      st = File.lstat(File.join(@local_models, "#{n}.rb"))
      [n, st.ino, st.size, st.mtime.to_r, st.ctime.to_r].join(':')
    end
    st = File.lstat(@checker)     # the image's own file, outside the engine's folder
    parts << [@checker, st.ino, st.size, st.mtime.to_r, @check_limit].join(':')
    Digest::SHA256.hexdigest((parts + listed).join("\n"))
  rescue SystemCallError
    ''
  end

  # What Oxidized's own loader says of the engine folder's models: the
  # names that it accepts, and those that took over check_limit seconds
  # each, or nil when it couldn't say. models.rb --local, in a process of
  # its own (and each file in one of its own), as the engine's user (this
  # pass's), killed after CHECK_MAX seconds in all. A model's code runs
  # there as it would in Oxidized, and never in this process. A name on the
  # image's list (LISTED) goes as +NAME: the loader may fall back to the
  # gem's file for it, in the same process.
  def check_models(names, listed)
    args = names.map { |n| listed.include?(n) ? "+#{n}" : n }
    out, wr = IO.pipe
    pid = @checking = Process.spawn(RbConfig.ruby, @checker, '--local', @local_models, @check_limit.to_s,
                                    *args, in: File::NULL, out: wr, err: File::NULL, pgroup: true,
                                    chdir: '/')
    wr.close
    limit = [(@check_limit * names.size) + 10, CHECK_MAX].min
    text = read_until(out, Process.clock_gettime(Process::CLOCK_MONOTONIC) + limit)
    begin
      Process.kill('KILL', -pid) if text.nil?   # its own process group, as this user
    rescue SystemCallError
      nil
    end
    _, status = Process.wait2(pid)
    @checking = nil
    return nil if text.nil? || !status.success?

    said = text.split("\n")
    [said.select { |m| m.match?(MODEL) && names.include?(m) },
     said.map { |m| m[1..] if m.start_with?('?') }.compact.select { |m| names.include?(m) }]
  rescue SystemCallError
    nil
  ensure
    out&.close
  end

  # what a pipe holds until it closes, or nil after the deadline or past
  # MODELS_MAX bytes
  def read_until(io, deadline)
    text = +''
    loop do
      left = deadline - Process.clock_gettime(Process::CLOCK_MONOTONIC)
      return nil if left <= 0 || !io.wait_readable(left)

      chunk = io.read_nonblock(65_536, exception: false)
      return text if chunk.nil?
      next if chunk == :wait_readable

      text << chunk
      return nil if text.bytesize > MODELS_MAX
    end
  end

  # patchbay's devices: [[name, address, line, model]] of those whose model
  # Oxidized has, and [[name, address, model]] of the others
  def sort_out(all, models)
    known, odd = all.partition { |_, _, m, _| models.include?(m) }
    [known.map { |n, a, m, l| [n, a, l, m] }, odd.map { |n, a, m, _| [n, a, m] }]
  end

  # a model's name for a log line or state.json: never anything else from
  # the line
  def shown(model)
    model.match?(/\A[A-Za-z0-9_.-]{1,64}\z/) ? model : ''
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
      next unless doc['name'].is_a?(String) && doc['name'].match?(NAME)
      next unless doc['address'].is_a?(String) && doc['address'].match?(ADDRESS)
      next unless doc['keys'].is_a?(Array) &&
                  doc['keys'].all? { |k| k.is_a?(String) && k.match?(FINGERPRINT) }
      # the key to record next (#460): with one, the request may forget none
      next unless doc['expect'].nil? || (doc['expect'].is_a?(String) && doc['expect'].match?(FINGERPRINT))
      next if doc['keys'].empty? && doc['expect'].nil?

      doc
    rescue SystemCallError, JSON::ParserError, Refused, ArgumentError, EncodingError
      nil          # ArgumentError: a field with bytes that aren't UTF-8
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
  # PREFER: the key types to ask for first (`host_key_order`), as Oxidized
  # does for a key that it has on file; then the model's host key types.
  # LIMIT: the seconds that the exchange may take, at most FETCH_MAX.
  # OPTS: the algorithms of the device's model (`ssh_settings`), first, as
  # Oxidized passes them (#448).
  def fetch(address, prefer = nil, limit = FETCH_MAX, opts = {})
    cap = Capture.new
    opts = { port: 22, timeout: [10, limit].min, verify_host_key: cap,
             append_all_supported_algorithms: true, logger: Logger.new(File::NULL) }.merge(opts)
    order = host_key_order(prefer)
    opts[:host_key] = (order + Array(opts[:host_key])).uniq unless order.empty?
    Timeout.timeout([FETCH_MAX, limit].min) do
      session = Net::SSH::Transport::Session.new(address, **opts)
      session.close
    end
    cap.type && "#{host(address)} #{cap.type} #{Base64.strict_encode64(cap.blob)}"
  rescue StandardError, Timeout::Error
    nil
  end

  # The host key algorithms to ask for first, for keys of these TYPES: an
  # ssh-rsa key also signs with rsa-sha2-512 and rsa-sha2-256, which come
  # first, as net-ssh orders them for a key on file. The library appends
  # every other algorithm that it has (append_all_supported_algorithms).
  def host_key_order(types)
    Array(types).select { |t| TYPES.include?(t) }
                .flat_map { |t| t == 'ssh-rsa' ? %w[rsa-sha2-512 rsa-sha2-256 ssh-rsa] : [t] }.uniq
  end

  # One device's key, as `fetch` gets it, with OPTS, its model's algorithms.
  # For an address that expects a key
  # (WANT, #460), the exchange asks first for the types of the key that it
  # forgot, and when the device presents another key, it asks for each other
  # type in turn, until the device presents the expected one: a device has a
  # key of each of several types, and which one an exchange gets depends on
  # the order asked in. Otherwise the first key, which the engine declines.
  def fetch_expected(address, want, opts = {})
    first = fetch(address, want && want['types'], FETCH_MAX, opts)
    return first unless want && first && fingerprint(first) != want['fingerprint']

    # the other types within EXPECT_MAX seconds in all, each exchange
    # within the time left, so the pass ends
    deadline = monotonic + EXPECT_MAX
    (TYPES - Array(want['types'])).each do |type|
      left = deadline - monotonic
      break if left < 1

      line = fetch(address, [type], [FETCH_MAX, left].min, opts)
      return line if line && fingerprint(line) == want['fingerprint']
    end
    first
  end

  def monotonic
    Process.clock_gettime(Process::CLOCK_MONOTONIC)
  end

  # known_hosts lines for these [address, opts] pairs: from `fetch`,
  # several at a time, or from a program that prints ssh-keyscan's lines (the
  # tests' stand-in), asked once for each set of algorithms, which it gets
  # as options (--kex a,b --host-key c ... -- address...).
  # EXPECTED: host => the key that a request expects there (@expected).
  def scan(asks, expected = {})
    found = []
    asks.each_slice(BATCH) do |batch|
      lines = if @keyscan
                batch.group_by { |_, o| o }.flat_map do |opts, pairs|
                  flags = opts.sort_by { |k, _| k.to_s }.flat_map { |k, v| ["--#{k.to_s.tr('_', '-')}", v.join(',')] }
                  IO.popen([@keyscan, *flags, '--', *pairs.map(&:first)], err: File::NULL, &:read).to_s.lines
                end
              else
                require 'logger'
                require 'net/ssh'
                require 'timeout'
                batch.map { |a, o| Thread.new { fetch_expected(a, expected[host(a)], o) } }.map(&:value).compact
              end
      wanted = batch.map { |a, _| host(a) }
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
    state = load_state
    models = known_models(state, now)
    listed, odd = sort_out(devices, models)
    lines = known_lines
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
        # the types of the keys forgotten, which the next exchange asks for first
        types = gone.map { |l| l.split[1] }.select { |t| TYPES.include?(t) }.uniq
        forgotten[req['nonce']]['types'] = types unless types.empty?
        listed.each { |n, a, _| tried[[n, a]] = now if host(a) == h }
        say "forgot the SSH host key of #{req['name']} at #{h}, as patchbay asked"
      end
      # a request stays until patchbay writes another for the device
      keep = asked.map { |r| r['nonce'] }
      forgotten.select! { |nonce, _| keep.include?(nonce) }
    end
    # the key that each address may record next, where a request names one
    # (#460), and the key types to ask for first
    # Only a request of a device that patchbay lists at that address counts:
    # one left behind by a device that patchbay removed, or that moved to
    # another address, never holds the address back from another device.
    @expected = {}
    here = listed.map { |n, a, _| [n, host(a)] }
    asked.each do |req|
      next unless req['expect'] && here.include?([req['name'], host(req['address'])])

      was = forgotten[req['nonce']]
      types = was.is_a?(Hash) && was['types'].is_a?(Array) ? was['types'].select { |t| TYPES.include?(t) } : []
      @expected[host(req['address'])] = { 'fingerprint' => req['expect'], 'types' => types }
    end
    # the key that a device presented and the engine declined, as the last
    # pass said, while the request expects the same key
    @declined = {}
    seen.each do |name, info|
      next unless info.is_a?(Hash) && info['address'].is_a?(String) &&
                  info['refused'].is_a?(String) && info['refused'].match?(FINGERPRINT)
      next unless (want = @expected[host(info['address'])]) && want['fingerprint'] == info['expect']

      @declined[[name, info['address']]] = info['refused']
    end

    odd.each do |n, _, m|
      was = seen[n]
      next if was.is_a?(Hash) && was['state'] == 'unknown_model' && was['model'] == shown(m) &&
              (was['model_file'] == true) == model_file?(m)

      why = if shown(m).empty?
              'Oxidized has no model (unreadable)'
            elsif @refused.include?(@alias_of[m])
              "Oxidized maps #{m} to #{@alias_of[m]}, and its loader doesn't take model/#{@alias_of[m]}.rb"
            elsif @linked.include?(m)
              "model/#{m}.rb isn't a plain file"
            elsif model_file?(m)
              "Oxidized's loader doesn't take model/#{m}.rb, which needs to load and define a " \
                "model class named #{m} in any case"
            else
              "Oxidized has no model #{m}"
            end
      say "left #{n} out of Oxidized's list: #{why}"
    end

    # first what changes without a scan, which can take a while: a device
    # or a login that patchbay removed leaves Oxidized's list at once, and a
    # forgotten key goes at once
    save(listed, odd, models, lines, seen, tried, forgotten, mounted, now)
    keys = index(lines)
    due = listed.reject { |n, a, _| keys.key?(host(a)) }
                .select { |n, a, _| (t = tried[[n, a]]).nil? || now - t >= RETRY }
                .first(SCAN_MAX)
    return if due.empty?

    # one exchange for each address, with the algorithms of the first device
    # there: known_hosts holds one key for an address, of the type it presented
    ssh = ssh_settings
    asks = {}
    due.each { |_, a, _, m| asks[host(a)] ||= [a, ssh.fetch(settings_name(m), {})] }
    got = scan(asks.values, @expected)
    got = expected_only(got, due)
    lines.concat(got)
    due.each { |n, a, _| tried[[n, a]] = now }
    got.map { |l| hosts_of(l).first }.uniq.each do |h|
      names = listed.select { |_, a, _| host(a) == h }.map(&:first)
      say "recorded the SSH host key of #{names.join(', ')} at #{h}"
    end
    # the list as patchbay has it now, not as it was before the scan
    listed, odd = sort_out(devices, models) if owned?(@list)
    save(listed, odd, models, lines, seen, tried, forgotten, mounted, now)
  end

  # GOT, without each key for an address that expects another (#460): the
  # devices at that address are declined (@declined) until one presents
  # the expected key, and the log says so once
  def expected_only(got, due)
    kept = []
    got.group_by { |l| hosts_of(l).first }.each do |h, found|
      want = @expected[h]
      next kept.concat(found) unless want

      match = found.select { |l| fingerprint(l) == want['fingerprint'] }
      names = due.select { |_, a, _| host(a) == h }
      names.each do |n, a, _|
        if match.empty?
          shown = fingerprint(found.first)
          say "didn't record the SSH host key that #{n} at #{h} presented (#{shown}): patchbay's " \
              "request named #{want['fingerprint']}" unless @declined[[n, a]] == shown
          @declined[[n, a]] = shown
        else
          @declined.delete([n, a])
        end
      end
      kept.concat(match)
    end
    kept
  end

  def save(listed, odd, models, lines, seen, tried, forgotten, mounted, now)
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
      # the key that the device presented and the engine declined, while a
      # request still expects another (#460)
      want = @expected && @expected[host(address)]
      if !has && want && (shown = @declined && @declined[[name, address]])
        entry['refused'] = shown
        entry['expect'] = want['fingerprint']
      end
      devices_state[name] = entry
    end
    odd.each do |name, address, model|
      devices_state[name] = { 'address' => address, 'state' => 'unknown_model', 'model' => shown(model) }
      # the engine's folder has model/<model>.rb, which the loader doesn't take
      devices_state[name]['model_file'] = true if model_file?(model)
    end

    write(@known, lines.map { |l| "#{l}\n" }.join, 0o640)
    keyed = listed.select { |_, a, _| keys.key?(host(a)) }
    head = "#{MARK}\n# The config backup engine writes this copy of router.db: the devices whose SSH\n" \
           "# host key it has recorded. Oxidized reads it.\n"
    write(@keyed, head + keyed.map { |_, _, l| "#{l}\n" }.join, 0o400)
    doc = { 'format' => 1, 'requests' => mounted, 'devices' => devices_state, 'forgotten' => forgotten,
            'models' => models, 'settings_names' => settings_names(models) }
    doc['local_models'] = @checked if @checked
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

  # A pass's child leaves as soon as this process ends, on a stop signal
  # or otherwise: it watches a pipe whose one writer this process holds.
  # Signaling the child wouldn't do: it runs as the engine's user, and the
  # container has no KILL capability, so this process, root, may not signal
  # it.
  def run(once)
    unless @keyscan     # the key exchange's library, loaded once, before any fork
      require 'logger'
      require 'net/ssh'
      require 'timeout'
    end
    watch, alive = IO.pipe
    %w[TERM INT].each { |sig| trap(sig) { exit 0 } }
    loop do
      @child = fork do
        %w[TERM INT].each { |sig| trap(sig, 'DEFAULT') }
        alive.close
        Thread.new do
          watch.read            # returns once this process's parent has ended
          begin
            Process.kill('KILL', -@checking) if @checking   # and the loader's, if it runs
          rescue SystemCallError
            nil
          end
          exit!(1)
        end
        begin
          one_pass
          exit!(0)
        rescue Refused => e
          say "host keys: #{e.message}"
        rescue SystemCallError, IOError => e
          say "host keys: #{e.class.name.split('::').last}: #{e.message.split(' @ ').first}"
        rescue StandardError => e
          # its message could quote a file's text: the class's name only
          say "host keys: the pass failed (#{e.class.name}); the next one tries again"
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
                       mounts: opt.call('--mounts', '/proc/self/mountinfo'),
                       models: opt.call('--models', '/usr/local/lib/patchbay/models'),
                       aliases: opt.call('--aliases', '/usr/local/lib/patchbay/model_aliases'),
                       classes: opt.call('--classes', '/usr/local/lib/patchbay/model_classes'),
                       checker: opt.call('--checker', '/usr/local/lib/patchbay/models.rb'),
                       check_limit: Integer(opt.call('--check-limit', PatchbayHostKeys::CHECK_LIMIT)))
                  .run(args.include?('--once'))
end
