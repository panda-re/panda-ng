#!/bin/bash

# Note: GENERATED_FILES created by syscall_parser.py contain information from
#	    all architectures. This means that we currently need
#		to run the script exactly once.
# PYTHON: a python3 with jinja2 (default: python3).
set -e
cd "$(dirname "$0")"
# Start empty, so that no removed target's files stay.
rm -f ../generated/*
"${PYTHON:-python3}" syscall_parser.py --generate-info \
	--context-target ../generated-in/context_target.json \
	-t linux:arm -t linux:arm64 -t linux:riscv32 -t linux:riscv64 -t linux:loongarch64 -t linux:x86 -t linux:x64 -t linux:mips -t linux:mips64n32 -t linux:mips64 \
	-t linux:ppc -t linux:ppc64

# vim: set tabstop=4 softtabstop=4 noexpandtab :
