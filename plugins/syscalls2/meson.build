dso_info = run_command('find', 'generated', '-name', 'dso_info_*.c',
                        check: true,
                        capture: true).stdout().strip().split('\n')

foreach dso: dso_info
    dso_basename = dso.split('/')[-1].split('.')[0]

    shared_library('syscalls2_'+dso_basename,
        dso
    )
endforeach

syscall_tables = run_command(
                'find', 'generated', '-name', 'syscall_table_*.cpp',
                check: true,
                capture: true).stdout().strip().split('\n')

sources += files('syscalls2.cpp', 'syscalls2_info.c') + files(syscall_tables)