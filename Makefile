# The LLVM driver owns the bootstrap, linker flags and fixed-point check.
.DEFAULT_GOAL := all
PYTHON ?= python3
BUILD := build

PORTABLE := clean uninstall test-launcher
NATIVE := all self-host native-fixed-point install check-examples test test-examples test-mica test-model-checker test-gpu
GOALS := $(if $(MAKECMDGOALS),$(MAKECMDGOALS),all)
HOST := $(shell uname -s)/$(shell uname -m)

.PHONY: $(PORTABLE) $(NATIVE)
LINUX_HOSTS := Linux/x86_64 Linux/aarch64 Linux/arm64
SUPPORTED_HOSTS := Darwin/arm64 $(LINUX_HOSTS)

ifneq ($(filter-out $(PORTABLE),$(GOALS)),)
ifeq ($(filter $(HOST),$(SUPPORTED_HOSTS)),)
$(error The native LLVM build requires Darwin/arm64, Linux/x86_64, or Linux/aarch64, found $(HOST))
endif
endif

ifneq ($(filter $(HOST),$(LINUX_HOSTS)),)
COMPILER := build/linux/thea-compiler
TOOLING_BIN := build/linux/thea-tooling
CLI_BIN := build/linux/thea
BUILD_SCRIPT := tools/build_linux.py
EXTRA_TOOL_SOURCES := tools/build_linux.py $(wildcard tools/direct_ir_x64/*.c tools/direct_ir_x64/*.h) tools/direct_ir_x64/build.py
else
COMPILER := build/mac/thea-compiler
TOOLING_BIN := build/mac/thea-tooling
CLI_BIN := build/mac/thea
BUILD_SCRIPT := tools/build_macos.py
EXTRA_TOOL_SOURCES := tools/build_macos.py tools/thea_fast_m6.c
endif

SOURCES := $(shell find src/compiler src/language src/bridge/ffi library tools/cli -type f \
    \( -name '*.th' -o -name '*.c' -o -name '*.h' -o -name '*.m' \))
SOURCES += $(EXTRA_TOOL_SOURCES) tools/build_common.py tools/library_layout.py tools/linux_recovery_host.py tools/tooling.th

all: $(COMPILER) build/thea

# Explicit proofs always run all three stages. Rebuild missing tooling/CLI too.
self-host native-fixed-point: all
ifneq ($(filter self-host native-fixed-point,$(GOALS)),)
.PHONY: $(COMPILER)
endif
ifeq ($(wildcard $(TOOLING_BIN)),)
.PHONY: $(COMPILER)
endif
ifeq ($(wildcard $(CLI_BIN)),)
.PHONY: $(COMPILER)
endif
$(COMPILER): $(SOURCES)
	$(PYTHON) $(BUILD_SCRIPT) --self-host

build/thea: bin/thea
	@mkdir -p $(@D)
	@cp $< $@.tmp && mv -f $@.tmp $@

install: all
	$(if $(PREFIX),PREFIX="$(PREFIX)") $(if $(DESTDIR),DESTDIR="$(DESTDIR)") ./tools/install.sh

uninstall:
	$(if $(PREFIX),PREFIX="$(PREFIX)") $(if $(DESTDIR),DESTDIR="$(DESTDIR)") ./tools/install.sh --uninstall

check-examples: all
	@find examples -type f -name '*.th' -exec sh -ec \
	    'for file do "$(COMPILER)" check "$$file" "" library; done' sh {} +

test: check-examples test-examples test-launcher
	$(PYTHON) tests/stdlib/layout.py
	$(PYTHON) tests/stdlib/core_stdlib.py
ifneq ($(filter $(HOST),$(LINUX_HOSTS)),)
	$(PYTHON) tests/runtime/linux_x64.py
else
	$(PYTHON) tests/compiler/diagnostics_fuzz.py diagnostics
	$(PYTHON) tests/cli/lsp_and_tooling.py
endif

test-examples: all test-mica test-model-checker
	build/thea compile examples/datalog/main.th build/datalog
	$(PYTHON) examples/datalog/verify.py
	$(PYTHON) examples/pattern/verify.py
	$(PYTHON) examples/delivery_planner/verify.py

test-mica: all
	$(PYTHON) examples/mica/verify.py

test-model-checker: all
	build/thea compile examples/model_checker/main.th build/model-checker-cli
	$(PYTHON) examples/model_checker/verify.py --native build/model-checker-cli

test-gpu: all
	$(PYTHON) tests/run.py --suite gpu
ifeq ($(HOST),Darwin/arm64)
	$(PYTHON) tests/cli/agent_mcp_gpu.py
endif

test-launcher:
	$(PYTHON) tests/cli/launcher.py

clean:
	rm -rf $(BUILD)
