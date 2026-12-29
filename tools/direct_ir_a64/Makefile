ifeq ($(origin CC),default)
CC := /usr/bin/clang
endif
ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST)))/../..)
MAC_BUILD := $(ROOT)/build/mac
OBJ_DIR := $(MAC_BUILD)/obj
BIN := $(MAC_BUILD)/thea-direct-a64
DYLIB := $(MAC_BUILD)/libthea_runtime_mac.dylib
SAN_BIN := $(MAC_BUILD)/thea-direct-a64-san

CFLAGS := -std=c23 -mcpu=native -Wall -Wextra -Werror -Wshadow -O3
LDFLAGS := -Wl,-stack_size,0x2000000
RT_CFLAGS := -std=c11 -O3 -mcpu=native -ffp-contract=off -fno-fast-math -Wall -Wextra -Werror -I$(ROOT)/src/bridge/ffi
SOURCES := $(sort $(wildcard src/*.c))

RT_OBJS := \
	$(OBJ_DIR)/thea_llvm_runtime.o \
	$(OBJ_DIR)/callback_scope.o \
	$(OBJ_DIR)/threads.o \
	$(OBJ_DIR)/sys.o \
	$(OBJ_DIR)/owned_buffer.o \
	$(OBJ_DIR)/arena.o

.PHONY: all compiler runtime sanitize test clean

all: $(BIN) $(DYLIB)

compiler: $(BIN)

runtime: $(DYLIB)

$(MAC_BUILD) $(OBJ_DIR):
	mkdir -p $@

$(OBJ_DIR)/thea_llvm_runtime.o: $(ROOT)/src/compiler/codegen/llvm/runtime/thea_llvm_runtime.c | $(OBJ_DIR)
	$(CC) $(RT_CFLAGS) -c $< -o $@

$(OBJ_DIR)/callback_scope.o: $(ROOT)/src/bridge/ffi/callback_scope.c $(ROOT)/src/bridge/ffi/callback_scope.h | $(OBJ_DIR)
	$(CC) $(RT_CFLAGS) -c $< -o $@

$(OBJ_DIR)/threads.o: $(ROOT)/src/bridge/ffi/threads.c $(ROOT)/src/bridge/ffi/threads.h $(ROOT)/src/bridge/ffi/callback_scope.h | $(OBJ_DIR)
	$(CC) $(RT_CFLAGS) -c $< -o $@

$(OBJ_DIR)/sys.o: $(ROOT)/src/bridge/ffi/sys.c | $(OBJ_DIR)
	$(CC) $(RT_CFLAGS) -c $< -o $@

$(OBJ_DIR)/owned_buffer.o: $(ROOT)/library/memory/owned_buffer.c | $(OBJ_DIR)
	$(CC) $(RT_CFLAGS) -c $< -o $@

$(OBJ_DIR)/arena.o: $(ROOT)/library/memory/arena.c | $(OBJ_DIR)
	$(CC) $(RT_CFLAGS) -c $< -o $@

$(DYLIB): $(RT_OBJS) Makefile | $(MAC_BUILD)
	$(CC) -dynamiclib $(RT_OBJS) -Wl,-install_name,@rpath/libthea_runtime_mac.dylib -lm -lpthread -o $@

$(BIN): $(SOURCES) src/ir.h Makefile | $(MAC_BUILD)
	$(CC) $(CFLAGS) $(SOURCES) $(LDFLAGS) -o $@

sanitize: $(SOURCES) src/ir.h $(DYLIB) Makefile | $(MAC_BUILD)
	$(CC) $(CFLAGS) -O1 -g -fsanitize=address,undefined -fno-sanitize-recover=all $(SOURCES) $(LDFLAGS) -o $(SAN_BIN)

test: all
	python3 $(ROOT)/tests/compiler/direct_ir_a64.py

clean:
	rm -f $(BIN) $(SAN_BIN) $(DYLIB)
