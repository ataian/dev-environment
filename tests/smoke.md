# Dev environment smoke

Run from the skill checkout on the machine running the Docker engine. The fixture
uses the caller's Docker CLI and Compose v2.

```bash
python3 -B tests/dev_environment_smoke.py
```

The script creates a temporary project with one Git checkout and renders the
Compose template from `references/toolchain.md` with a free loopback port. It
runs these commands in order, using the temporary paths for `$project`,
`$staging` and `$port`:

```bash
python3 -B scripts/install.py --project "$project" --rendered "$staging"
python3 -B scripts/install.py --project "$project" --rendered "$staging"
"$project/dev/dev.sh" preflight
"$project/dev/dev.sh" build
"$project/dev/dev.sh" check
"$project/dev/dev.sh" test
"$project/dev/dev.sh" start
# GET http://127.0.0.1:$port/ with bounded retries.
"$project/dev/dev.sh" stop
"$project/dev/dev.sh" nosuchverb
```

The second install must leave the published bytes identical. Launcher commands
run from the checkout. The build output must be owned and writable by the
caller, and the HTTP request must return status 200 while the stack runs.
Each command must exit 0 except `nosuchverb`, which must exit 2. The script
removes its temporary project and fixture image tags.
