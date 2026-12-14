#!/usr/bin/env ruby
# frozen_string_literal: true

# patchbay-config-backup: the models that this Oxidized has (#425), listed
# once, when the image is built, with Oxidized's own code. The Dockerfile
# writes the list, one name for each line, to /usr/local/lib/patchbay/models,
# and both devices.sh (`usable_here`) and hostkeys.rb read it from there.
#
# - Each model in the gem's lib/oxidized/model that Oxidized's loader
#   (Oxidized::Manager.load) loads. The files beside the models there
#   (model.rb, outputs.rb, macros.rb, dslcommands.rb, dslsetup.rb) define no
#   model, and one whose file fails to load (supermicro, in 0.38.1) is left
#   out too: Oxidized would refuse it as well.
# - Each alias of Oxidized's own default model_map (cisco, juniper, and
#   yunshan, in 0.38.1) whose model is on the list: the CSV source maps a
#   line's model through it before it looks the model up. The config that
#   patchbay writes sets no model_map of its own.
#
# A model counts only as a class that is one of Oxidized's models
# (`model?`): the loader itself takes any top-level constant with the
# file's name, so model/set.rb would find Ruby's Set, and Oxidized would
# fail on each run ("undefined method `prompt' for Set").
#
# A model in the engine's own folder (model/<name>.rb, which Oxidized's
# loader tries first) counts too, when the loader accepts it: the file must
# load, and define a model class whose name is the file's, in any case.
# Else the loader falls back to the gem's models, and finds none. A file
# that overrides one of the gem's models (+NAME below) may also leave the
# model to the gem's file, which the loader falls back to, in the same
# process: the gem's file must then still load, after the engine's ran, and
# define the model. Neither file may fail as it loads: Oxidized would stop.
# hostkeys.rb asks for that at run time, as the engine's user, under a time
# limit:
#
#     models.rb --local DIR SECONDS NAME|+NAME...
#
# prints each NAME whose DIR/NAME.rb Oxidized's loader accepts, and ?NAME
# for each one that took over SECONDS to load. What a model prints as it
# loads goes nowhere.
#
#     models.rb --aliases
#
# prints each alias of the default model_map with its model ("cisco ios"),
# so that hostkeys.rb can leave out an alias of a model whose file in the
# engine's folder fails.
#
#     models.rb --classes
#
# prints each model whose class has another model's name, with that name
# ("iosxe ios": iosxe.rb says IOSXE = IOS). Oxidized reads a model's settings,
# such as the SSH algorithms under `models:` (#448), under its class's name,
# so hostkeys.rb scans an iosxe device with the algorithms of ios.
#
# Why it matters: Oxidized logs the whole node, password and enable password
# included, for a device whose model it hasn't got (lib/oxidized/nodes.rb,
# `rescue ModelNotFound`), at each start and each reload. So hostkeys.rb
# copies a device into the list that Oxidized reads only when its model is
# one that Oxidized has.

require 'oxidized'
require 'tmpdir'

NAME = /\A[a-z0-9_]{1,40}\z/

# whether what Oxidized::Manager.load returned is the model NAME
def model?(loaded, name)
  loaded.is_a?(Hash) && loaded[name].is_a?(Class) && loaded[name] < Oxidized::Model ? true : false
end

if ARGV.first == '--local'
  dir = ARGV[1].to_s
  limit = Float(ARGV[2])
  out = $stdout.dup
  $stdout.reopen(File::NULL)
  # each file in a process of its own: a class that one file defines, or an
  # exit in one, changes nothing for the next, as in Oxidized, which loads
  # only the models that its devices name
  said = ARGV.drop(3).map do |arg|
    override = arg.start_with?('+')       # the gem has this model too
    name = arg.delete_prefix('+')
    next unless name.match?(NAME) && File.lstat(File.join(dir, "#{name}.rb")).file?

    r, w = IO.pipe
    pid = fork do
      r.close
      loaded = begin
        got = Oxidized::Manager.load(dir, name, Object)
        # false: no class of that name, or a LoadError, so the loader falls
        # back to the gem's file, as here, after the engine's file ran
        got == false && override ? Oxidized::Manager.load(Oxidized::Config::MODEL_DIR, name, Object) : got
      rescue StandardError, ScriptError
        nil                 # Oxidized would stop: the loader rescues LoadError alone
      end
      w.write('1') if model?(loaded, name)
      w.close
      exit!(0)
    end
    w.close
    text = +''
    deadline = Process.clock_gettime(Process::CLOCK_MONOTONIC) + limit
    done = loop do
      left = deadline - Process.clock_gettime(Process::CLOCK_MONOTONIC)
      break false if left <= 0 || !IO.select([r], nil, nil, left)

      chunk = r.read_nonblock(16, exception: false)
      break true if chunk.nil?
      next if chunk == :wait_readable

      text << chunk
      break true if text.bytesize >= 16
    end
    r.close
    begin
      Process.kill('KILL', pid) unless done
    rescue SystemCallError
      nil
    end
    Process.wait(pid)
    if !done
      "?#{name}"            # it took longer than the limit
    elsif text == '1'
      name
    end
  rescue SystemCallError
    nil
  end.compact
  out.puts(said)
  out.flush
  exit!(0)
end

# the defaults that Oxidized::Config sets, from a config of its own, in a
# folder that goes away afterward
map = Dir.mktmpdir do |home|
  File.write(File.join(home, 'config'), "---\nmodel: junos\n")
  Oxidized::Config.load(home_dir: home).cfg.model_map
end

dir = File.join(Gem::Specification.find_by_name('oxidized').gem_dir, 'lib', 'oxidized', 'model')
classes = {}
models = Dir.children(dir).sort.filter_map do |file|
  name = file.delete_suffix('.rb')
  next unless file.end_with?('.rb') && name.match?(NAME)

  loaded = begin
    Oxidized::Manager.load(dir, name, Object)
  rescue StandardError, ScriptError
    false
  end
  next unless model?(loaded, name)

  # the name Oxidized reads the model's settings under (lib/oxidized/config/vars.rb)
  read_as = loaded[name].name.to_s.downcase
  classes[name] = read_as if read_as != name && read_as.match?(NAME)
  name
end

aliases = []
map.each do |from, to|
  aliases << [from, to.to_s] if from.is_a?(String) && from.match?(NAME) && models.include?(to.to_s)
end

if ARGV.first == '--aliases'
  puts(aliases.sort.map { |pair| pair.join(' ') })
elsif ARGV.first == '--classes'
  puts(classes.select { |_, to| models.include?(to) }.sort.map { |pair| pair.join(' ') })
else
  puts((models + aliases.map(&:first)).uniq.sort)
end
