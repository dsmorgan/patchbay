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
# A model in the engine's own folder (model/<name>.rb, which Oxidized's
# loader tries first) counts too, when the loader accepts it: the file must
# load, and define a class whose name is the file's, in any case. Else the
# loader falls back to the gem's models, and finds none. hostkeys.rb asks
# for that at run time, as the engine's user, under a time limit:
#
#     models.rb --local DIR NAME...
#
# prints each NAME whose DIR/NAME.rb Oxidized's loader accepts. What a model
# prints as it loads goes nowhere.
#
# Why it matters: Oxidized logs the whole node, password and enable password
# included, for a device whose model it hasn't got (lib/oxidized/nodes.rb,
# `rescue ModelNotFound`), at each start and each reload. So hostkeys.rb
# copies a device into the list that Oxidized reads only when its model is
# one that Oxidized has.

require 'oxidized'
require 'tmpdir'

NAME = /\A[a-z0-9_]{1,40}\z/

if ARGV.first == '--local'
  dir = ARGV[1].to_s
  out = $stdout.dup
  $stdout.reopen(File::NULL)
  accepted = ARGV.drop(2).select do |name|
    next false unless name.match?(NAME) && File.lstat(File.join(dir, "#{name}.rb")).file?

    loaded = Oxidized::Manager.load(dir, name, Object)
    loaded.is_a?(Hash) && loaded.key?(name)
  rescue StandardError, ScriptError
    false
  end
  out.puts(accepted)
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
models = Dir.children(dir).sort.filter_map do |file|
  name = file.delete_suffix('.rb')
  next unless file.end_with?('.rb') && name.match?(NAME)

  loaded = begin
    Oxidized::Manager.load(dir, name, Object)
  rescue StandardError, ScriptError
    false
  end
  name if loaded.is_a?(Hash) && loaded.key?(name)
end

aliases = []
map.each do |from, to|
  aliases << from if from.is_a?(String) && from.match?(NAME) && models.include?(to.to_s)
end

puts((models + aliases).uniq.sort)
