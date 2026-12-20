.PHONY: build install clean clean-cache test tidy check integration license-check tooling-check plugin-check

CACHE_DIR := $(CURDIR)/.cache
GOCACHE := $(CACHE_DIR)/go-build
GOMODCACHE := $(CACHE_DIR)/go-mod
GOFLAGS := -modcacherw
GO := env GOCACHE=$(GOCACHE) GOMODCACHE=$(GOMODCACHE) GOFLAGS=$(GOFLAGS) go
PYTHON ?= python3
NODE ?= node
PREFIX ?= $(HOME)/.local
# The default is the release version shared with Cairn's source distribution,
# so `make -C garden build` and `garden --version` agree with the package. A blind
# acceptance run found the documented path reporting `dev`; only an explicit
# VERSION= on the command line may override it.
ifndef VERSION
VERSION := $(shell $(PYTHON) -c 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb"))["project"]["version"])' $(CURDIR)/../pyproject.toml)
endif
ifeq ($(strip $(VERSION)),)
$(error cannot read the release version from ../pyproject.toml; pass VERSION= explicitly)
endif
VERSION_PACKAGE := github.com/veridian69/cairn/garden/cmd.version

$(CACHE_DIR):
	mkdir -p $(GOCACHE) $(GOMODCACHE)

build: $(CACHE_DIR)
	$(GO) build -trimpath -ldflags="-s -w -X $(VERSION_PACKAGE)=$(VERSION)" -o garden .

install: build
	./scripts/install-user --binary "$(CURDIR)/garden" --prefix "$(PREFIX)"

clean:
	rm -f garden

clean-cache:
	sudo rm -rf $(CACHE_DIR)

test: $(CACHE_DIR)
	$(GO) test ./... -timeout 60s

tidy: $(CACHE_DIR)
	$(GO) mod tidy

check: $(CACHE_DIR) tooling-check license-check plugin-check
	$(GO) vet ./...
	$(GO) test ./... -cover -timeout 60s
	$(GO) test -race ./... -timeout 120s

tooling-check:
	$(PYTHON) -c 'import sys; assert sys.version_info >= (3, 11), "Python 3.11+ required"'
	$(PYTHON) -m unittest discover -s integration -p 'test_*.py' -q
	$(PYTHON) -m py_compile scripts/install-user scripts/install-server scripts/garden-config scripts/garden-session

# The OpenCode plugin is TypeScript with no build step; Node 22.18+ strips types natively.
plugin-check:
	$(NODE) -e 'const [major, minor] = process.versions.node.split(".").map(Number); if (major < 22 || (major === 22 && minor < 18) || (major === 23 && minor < 6)) { console.error("Node 22.18+ required for the OpenCode plugin tests"); process.exit(1) }'
	$(NODE) --test plugins/opencode/garden.test.ts

license-check: $(CACHE_DIR)
	$(PYTHON) ./scripts/check-licenses

# Explicit opt-in: only starts a disposable local Cairn using this test runtime.
GARDEN_CAIRN_PYTHON ?= $(abspath ../.venv/bin/python)
integration: $(CACHE_DIR) build
	test -x "$(GARDEN_CAIRN_PYTHON)"
	GARDEN_CAIRN_PYTHON="$(GARDEN_CAIRN_PYTHON)" $(GO) test -count=1 -race -timeout 180s ./internal/garden -run '^(TestRealCairnGardenDelivery|TestRealCairnGardenTLSCompatibility)$$'
	GARDEN_TEST_BINARY="$(CURDIR)/garden" $(GO) test -count=1 -race -timeout 60s ./internal/attention -run '^TestAttentionAdaptersEndToEndWithCentralGarden$$'
	cd .. && CAIRN_REQUIRE_POSTGRES=1 GARDEN_TEST_BINARY="$(CURDIR)/garden" "$(GARDEN_CAIRN_PYTHON)" -m pytest tests/installer/test_garden_live.py -q -o addopts='' -p support.postgres
	GARDEN_TEST_BINARY="$(CURDIR)/garden" GARDEN_CAIRN_PYTHON="$(GARDEN_CAIRN_PYTHON)" "$(GARDEN_CAIRN_PYTHON)" -m unittest discover -s integration -p 'test_invite_e2e.py' -v
