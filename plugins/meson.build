plugin_list = run_command('cat', 'config.panda', check: true, capture: true).stdout().strip().split('\n')
# Absolute: the custom commands run in the build root, wherever that is.
fake_libc_include = meson.project_source_root() / 'utils/fake_libc_include'
plugin_ext = {}

# First pass: Generate extension headers
foreach plugin: plugin_list
    if fs.exists(join_paths(plugin, plugin+'_int.h'))
        build = meson.current_build_dir()
        in_h =  plugin / (plugin+'_int.h')
        out_h =  plugin+'_ext.h'
        
        # Store the custom target in the dictionary
        plugin_ext += {plugin: custom_target(plugin+'_ext_h',
            input: [in_h],
            output: [out_h],
            install_dir: 'plugin/' + plugin,
            install: true,
            # Plugins include it as <plugin>/<plugin>_ext.h; the copy at @OUTPUT@ is what meson
            # tracks and installs.
            command: [bin_sh, '-c', '"$1" "$2" "$3" "$4" "$5" && cp "$4" "$0"',
                '@OUTPUT@',
                python_exe, meson.project_source_root() / 'utils/scripts/apigen.py',
                '@INPUT@',
                join_paths('plugins', plugin, out_h),
                '-I' + fake_libc_include])}
    endif
endforeach

# The host's shared library suffix: the engine's libraries, cargo's cdylibs and the plugins
# (the engine loads plugins with its host DSO suffix) are .dylib on macOS.
shlib_suffix = host_machine.system() == 'darwin' ? 'dylib' : 'so'

# Second pass: Build plugins
foreach plugin: plugin_list
    if plugin.strip() == '' or plugin.startswith('#')
        continue
    endif
    build = meson.current_build_dir()
    plugin_build = build / plugin
    
    # message('building plugin ' + plugin)
    
    c_args = [
        '-DCOMPILING_PER_TARGET',
    ]
    cpp_args = [
        '-fpermissive',
        '-Wno-sign-compare',
        '-Wno-error',
        '-Wno-invalid-offsetof',
    ]
    includes = [
        include_directories(plugin),
        include_directories('../include'),
        include_directories('.'),
        panda_ng_include,
    ]
    link_args = [
        '-L' + build,
    ]
    dependencies = [glib]
    
    sources = []
    if fs.exists(join_paths(plugin, plugin+'_int.h'))
        # Use the stored custom target from the dictionary
        dependencies += declare_dependency(sources: plugin_ext[plugin])
    endif
    
    if fs.exists(join_paths(plugin, 'meson.build'))
        plugin_cflags = []
        subdir(plugin)
        foreach target: target_dirs
            # message('building plugin @0@ for target @1@'.format(plugin, target))
            config_target = keyval.load(join_paths(configs, target + '.mak'))
            if 'TARGET_BASE_ARCH' not in config_target
                config_target += {'TARGET_BASE_ARCH': config_target['TARGET_ARCH']}
            endif
            tgt = target.split('-')[0]

            # DT_NEEDED on this target's engine (top-level meson.build), and a RUNPATH to it.
            engine_link_args = []
            engine_lib = 'libpanda-' + target + '.' + shlib_suffix
            if engine_libdir != '' and fs.exists(engine_libdir / engine_lib)
                if host_machine.system() == 'darwin'
                    # ld64 has no -l:; the library's path links it (its install name is
                    # @rpath/<name>).
                    engine_link_args = [engine_libdir / engine_lib, '-Wl,-rpath,' + engine_libdir]
                else
                    engine_link_args = ['-L' + engine_libdir, '-l:' + engine_lib,
                                        '-Wl,-rpath,' + engine_libdir]
                endif
            else
                warning('no ' + engine_libdir / engine_lib + ': plugins for ' + target +
                        ' are not linked against the engine and load only next to an engine in the global scope')
            endif

            # also has a meson file, but just for changes
            cargo_toml = join_paths(plugin, 'Cargo.toml')
            if fs.exists(cargo_toml)
                # Rust plugins
                # cargo rustc: the link arguments reach the plugin's own link only.
                rust_build_cmd = [bin_cargo, 'rustc', '--lib',
                            '--no-default-features',
                            '--features', tgt,
                            '--manifest-path', '@INPUT0@',
                            '--target-dir', '@BUILD_ROOT@/plugins/rust/@0@/@1@'.format(plugin,tgt),
                            ]

                if get_option('plugin_debug_rust')
                    rust_build_cmd += ['--debug']
                    output_so = '@BUILD_ROOT@/plugins/rust/@0@/@1@/debug/lib@0@.@2@'.format(plugin,tgt,shlib_suffix)
                else
                    rust_build_cmd += ['--release']
                    output_so = '@BUILD_ROOT@/plugins/rust/@0@/@1@/release/lib@0@.@2@'.format(plugin,tgt,shlib_suffix)
                endif
                if engine_link_args.length() > 0
                    rust_build_cmd += ['--']
                    foreach a : engine_link_args
                        rust_build_cmd += ['-C', 'link-arg=' + a]
                    endforeach
                endif

                tgt1 = custom_target('panda-@0@_@1@'.format(plugin, tgt),
                    input: [cargo_toml]+ sources,
                    # A stamp cargo never writes; the _final copy below is what installs.
                    build_by_default: true,
                    build_always_stale: true,
                    output: ['rust_@0@_@1@'.format(plugin,tgt)],
                    command: rust_build_cmd,
                    )
                
                if target == 'mips'
                    rust_tgt = 'mipsel-softmmu'
                else
                    rust_tgt = target
                endif
                custom_target('panda-@0@_@1@_final'.format(plugin, tgt),
                    input: [tgt1],
                    build_by_default: true,
                    build_always_stale: true,
                    output: ['libpanda-@0@_@1@.@2@'.format(plugin, rust_tgt, shlib_suffix)],
                    install: true,
                    install_dir: 'plugin/' + plugin,
                    command: [bin_cp, output_so, '@OUTPUT0@'],
                )
            else
                # C/C++ plugins
                target_c_args = [
                    '-DCONFIG_TARGET="@0@-config-target.h"'.format(target),
                    '-DCONFIG_DEVICES="@0@-config-devices.h"'.format(target),
                    '-DPLUGIN_NAME="@0@"'.format(plugin),
                    '-DPANDA_TGT=@0@'.format(tgt),
                    '-D_GNU_SOURCE',
                    '-DTARGET_@0@=1'.format(config_target['TARGET_ARCH'].to_upper())
                ]
                target_link_args = ['-Lpanda-'+target]

                # Per plugin: a plugin without <plugin>.c[pp] (osi) would otherwise get the previous
                # plugin's main_src.
                has_main = false
                filtered_sources = []
                foreach f: sources
                    fpath = f.full_path()
                    if fpath.endswith(plugin + '.c') or fpath.endswith(plugin + '.cpp')
                        main_src = f
                        has_main = true
                    else
                        filtered_sources += f
                    endif
                endforeach

                if filtered_sources.length() == 0 or not has_main
                    shared_library('panda-@0@_@1@'.format(plugin, target),
                        sources,
                        c_args: c_args + target_c_args + plugin_cflags,
                        cpp_args: c_args + target_c_args + cpp_args + plugin_cflags + ['-DPLUGIN_MAIN'],
                        link_args: link_args + target_link_args + engine_link_args,
                        include_directories: includes,
                        dependencies: dependencies,
                        override_options: ['b_lundef=false', 'werror=false'])
                else
                    main_obj = static_library('panda-@0@_@1@_main'.format(plugin,target),
                    main_src,
                    c_args: c_args + target_c_args + plugin_cflags,
                    cpp_args: c_args + target_c_args + cpp_args + plugin_cflags + ['-DPLUGIN_MAIN'],
                    link_args: link_args + target_link_args,
                    include_directories: includes,
                    dependencies: dependencies,
                    override_options: ['b_lundef=false', 'werror=false'])

                    shared_library('panda-@0@_@1@'.format(plugin, target),
                        filtered_sources,
                        c_args: c_args + target_c_args + plugin_cflags,
                        cpp_args: c_args + target_c_args + cpp_args + plugin_cflags,
                        link_args: link_args + target_link_args + engine_link_args,
                        include_directories: includes,
                        # Whole: nothing in the other sources need reference init_plugin.
                        link_whole: main_obj,
                        dependencies: dependencies,
                        override_options: ['b_lundef=false', 'werror=false'])
                endif
        endif            
        endforeach
    else
        error('meson.build not found in plugin ' + plugin)
    endif
endforeach