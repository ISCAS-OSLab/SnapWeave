CXX ?= c++
CXXFLAGS ?= -O3 -DNDEBUG -std=c++17 -Wall -Wextra -Wpedantic
MANIFEST_BINARY ?= build/build_manifest_cpp

.PHONY: all
all: $(MANIFEST_BINARY)

$(MANIFEST_BINARY): build_manifest_cpp.cpp
	mkdir -p $(dir $@)
	$(CXX) $(CPPFLAGS) $(CXXFLAGS) $< $(LDFLAGS) -o $@
