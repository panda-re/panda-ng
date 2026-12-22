#include <stdint.h>
#include <stdbool.h>
#include "../syscalls2_info.h"
#define MAX_SYSCALL_NO {{max_syscall_no}}
#define MAX_SYSCALL_GENERIC_NO {{max_syscall_generic_no}}
#define MAX_SYSCALL_ARGS {{max_syscall_args}}

{% for syscall in syscalls -%}
{% if syscall.generic -%}
{% for no in syscall.nos -%}
static syscall_argtype_t argt_{{no}}[] = {
	{%- for arg in syscall.args -%}
	SYSCALL_ARG_{{arg.type}}{{ ', ' if not loop.last else ''}}
	{%- endfor -%}
};
static uint8_t argsz_{{no}}[] = {
	{%- for arg in syscall.args -%}
	sizeof({{arg.ctype}}){{ ', ' if not loop.last else ''}}
	{%- endfor -%}
};
static const char* const argn_{{no}}[] = {
	{%- for arg in syscall.args -%}
	"{{arg.name}}"{{ ', ' if not loop.last else ', 0'}}
	{%- endfor -%}
};
static const char* const argtn_{{no}}[] = {
	{%- for arg in syscall.args -%}
	"{{arg.struct_name}}"{{ ', ' if not loop.last else ', 0'}}
	{%- endfor -%}
};
{% endfor -%}
{% else -%}
/* skipping non generic system call {{syscall.name}}: {{syscall.nos}} */
{% endif %}
{%- endfor %}

syscall_info_t __syscall_info_a[] = {
	/* note that uninitialized values will be zeroed-out */
	{% for syscall in syscalls -%}
	{% if syscall.generic -%}
	{% for no in syscall.nos -%}
	[{{no}}] = {
		.no = {{no}},
		.name = "{{syscall.name}}",
		.nargs = {{syscall.args|length}},
		.argt = argt_{{no}},
		.argsz = argsz_{{no}},
		.argn = argn_{{no}},
		.argtn = argtn_{{no}},
		.noreturn = {{ 'true' if syscall.panda_noreturn else 'false' }}
	},
	{% endfor -%}
	{% else -%}
	/* skipping non generic system call {{syscall.name}}: {{syscall.nos}} */
	{% endif %}
	{%- endfor %}
};

syscall_meta_t __syscall_meta = {
	.max = MAX_SYSCALL_NO,
	.max_generic = MAX_SYSCALL_GENERIC_NO,
	.max_args = MAX_SYSCALL_ARGS
};

/* vim: set tabstop=4 softtabstop=4 noexpandtab ft=c: */
