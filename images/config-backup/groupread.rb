# frozen_string_literal: true

# patchbay-config-backup: group read on the engine's config and device list
# (#480), at each start, as the engine's user:
#
#   ruby groupread.rb DIR NAME...
#
# patchbay, which is in the engine's group, reads `config` and `router.db`
# only to tell whether they are its own, and never shows what they hold. A
# file written by hand with mode 0700 hides even that, and patchbay can only
# say that it can't read it. This gives the engine's group read on each NAME
# in DIR, and nothing else:
#
# - only a regular file, never through a link: lstat first, then open with
#   O_NOFOLLOW and O_NONBLOCK, and change the mode through that descriptor
#   (fchmod), only when it is the file that lstat saw and it has no other
#   name (a hard link to another of the engine's files stays as it is)
# - only a file that the engine's user owns, in the engine's group: the owner
#   changes the mode without CAP_FOWNER, which the container lacks, and group
#   read goes to the engine's group, never to another
# - group read alone: every other bit stays as it is
#
# What it can't tell apart: patchbay's group may rename one of the engine's
# own files at the top of the folder onto either name, and that file then
# gets group read too. The engine keeps nothing there that its group
# shouldn't read but these two files (its logs and the host keys are in
# folders of their own, which the group can't write in), so that gains
# nothing.
#
# It prints one line for each file that it changes and each that it can't,
# naming the file and its mode, never what the file holds.

PREFIX = "patchbay-config-backup:"

def say(line)
  puts "#{PREFIX} #{line}"
end

def mode(stat)
  format("%04o", stat.mode & 0o7777)
end

# group_read(path): the file that patchbay can't read now gets group read
def group_read(path)
  seen = begin
    File.lstat(path)
  rescue Errno::ENOENT
    return
  end
  return if seen.file? && seen.gid == Process.egid && (seen.mode & 0o040) != 0

  unless seen.file?
    say "left #{path} as it is: it isn't a regular file (#{seen.ftype}), so patchbay can't read it"
    return
  end
  if seen.uid != Process.euid || seen.gid != Process.egid
    say "couldn't give the engine's group read on #{path}: it belongs to " \
        "#{seen.uid}:#{seen.gid}, not to the engine's user and group " \
        "(#{Process.euid}:#{Process.egid}), so patchbay can't read it"
    return
  end
  File.open(path, File::RDONLY | File::NOFOLLOW | File::NONBLOCK) do |f|
    now = f.stat
    if !now.file? || now.dev != seen.dev || now.ino != seen.ino
      say "#{path} changed while it was opened: left as it is"
    elsif now.nlink != 1
      say "left #{path} as it is: it has #{now.nlink} names (hard links), so patchbay can't read it"
    else
      was = mode(now)
      f.chmod((now.mode & 0o7777) | 0o040)
      say "gave the engine's group read on #{path} (mode #{was}, now #{mode(f.stat)}), " \
          "so patchbay can tell whether it is its own"
    end
  end
rescue SystemCallError => e
  say "couldn't give the engine's group read on #{path} (#{e.message}), so patchbay can't read it"
end

dir = ARGV.shift or abort "usage: groupread.rb DIR NAME..."
ARGV.each do |name|
  abort "not a file's name: #{name.inspect}" if name.include?("/") || ["", ".", ".."].include?(name)
  group_read(File.join(dir, name))
end
