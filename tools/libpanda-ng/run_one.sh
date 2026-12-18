#!/bin/bash
if [ "$#" -ne 2 ]; then
   echo "run.sh [QEMU PATH] [libpanda*.so]"
   exit 1
fi

ROOT=$1
LIBPANDA=$2
LOCAL_DIR=$(dirname "$(realpath $0)")
BUILD_PY=$(realpath $LOCAL_DIR/build.py)

SCRIPT_DIR=$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )" &> /dev/null && pwd ) 

# On macOS the library's debug info stays in its objects, and gdb cannot load the library
# itself: it reads a dSYM bundle's DWARF file (named like the library) for the library's
# functions and variables, and each object (listed in the library's debug map) for the types
# that dsymutil leaves out of the dSYM because nothing live refers to them.
LOAD=()
if [ "$(uname -s)" = Darwin ]; then
   DSYM=$(mktemp -d)
   trap 'rm -rf "$DSYM"' EXIT
   dsymutil "$LIBPANDA" -o "$DSYM/lib.dSYM" || exit 1
   { echo "set confirm off"
     dsymutil -s "$LIBPANDA" | sed -nE "s/.*N_OSO.*'(.*)'.*/\1/p" |
       sed -E 's/\.a\(([^)]*)\)$/.a.p\/\1/; s/^/add-symbol-file /'
   } >"$DSYM/objects.gdb"
   LOAD=(-x "$DSYM/objects.gdb")
   LIBPANDA="$DSYM/lib.dSYM/Contents/Resources/DWARF/$(basename "$LIBPANDA")"
fi

gdb $LIBPANDA "${LOAD[@]}" -ex "set pagination off" -ex "source $BUILD_PY" -ex "extract_types $ROOT $LIBPANDA $SCRIPT_DIR" -ex "q"

if [ $? -ne 100 ]; then
    echo "Failed to extract types for $LIBPANDA"
    exit 1
else
   echo "Successfully extracted types"
   exit 0
fi