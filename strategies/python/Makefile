# SPDX-License-Identifier: MIT OR Apache-2.0
#
# The driver itself needs no build. Its libpathrs strategy needs pathrs, the
# Python bindings for libpathrs's C library, installed into the python3 on
# PATH, which is the one that runs the driver. The bindings come only as
# source from PyPI, and no distribution we use packages the C library, so:
#
# build/pathrs-<version>  libpathrs.so, built from the pathrs crate that the
#                         Rust driver's Cargo.lock pins, with its C header
# make (install)          installs pathrs of the same version into python3,
#                         unless it is installed and loads already
#
# The bindings' build looks for the header and library in the directory that
# PATHRS_SRC_ROOT names, laid out as libpathrs's source tree is. The rpath
# lets the installed bindings find libpathrs.so without LD_LIBRARY_PATH.

# The crate's version and source directory, from the Rust driver's lock file.
# cargo metadata downloads the crate if it isn't already.
CRATE := $(shell cargo metadata --format-version 1 --locked --manifest-path ../rust/Cargo.toml \
           | python3 -c 'import json, os, sys; p = next(p for p in json.load(sys.stdin)["packages"] if p["name"] == "pathrs"); print(p["version"], os.path.dirname(p["manifest_path"]))')
VERSION := $(word 1,$(CRATE))
SRC := $(word 2,$(CRATE))
ROOT := $(abspath build/pathrs-$(VERSION))
LIB := $(ROOT)/target/release/libpathrs.so

# The packages pathrs requires, pinned, so that a session's Python strategies
# run the same code as every other session's. CI's licence check lists the
# same packages.
PINS := cffi==2.1.1 pycparser==3.12 typing_extensions==4.16.0

.PHONY: install
install: $(LIB)
	@python3 -c 'import importlib.metadata as m, sys, pathrs; sys.exit(any(m.version(n) != v for n, v in (p.split("==") for p in sys.argv[1:])))' \
	    pathrs==$(VERSION) $(PINS) 2>/dev/null \
	  || PATHRS_SRC_ROOT=$(ROOT) LDFLAGS=-Wl,-rpath,$(ROOT)/target/release \
	       python3 -m pip install --quiet --no-cache-dir --force-reinstall pathrs==$(VERSION) $(PINS)

# The crate builds only a Rust library unless asked for another kind, and the
# capi feature adds the C functions. --cap-lints hides warnings about the
# crate's code, which isn't ours to fix. Building a new version first removes
# the builds of other versions, so that the only library the sources pattern
# in drivers.toml matches is this one.
$(LIB):
	find build -mindepth 1 -maxdepth 1 -name 'pathrs-*' ! -name 'pathrs-$(VERSION)' -exec rm -rf {} + 2>/dev/null || true
	CARGO_TARGET_DIR=$(ROOT)/target cargo rustc --quiet --release --locked \
	  --features capi --crate-type cdylib --manifest-path $(SRC)/Cargo.toml \
	  -- --cap-lints allow
	ln -sfn $(SRC)/include $(ROOT)/include

.PHONY: clean
clean:
	rm -rf build
