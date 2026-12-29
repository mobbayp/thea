# Submitting Thea to GitHub Linguist

This directory contains everything needed to propose official **Thea** language
detection and syntax highlighting upstream to
[`github-linguist/linguist`](https://github.com/github-linguist/linguist).

## Honest Prerequisite Check (Read First!)

GitHub Linguist enforces a **real-world public adoption threshold** before
accepting a new language (historically **≥ 200 unique public GitHub repositories**
containing `.th` / `.thea` Thea code, verified by maintainers via GitHub Code
Search).

- Until Thea crosses that public repository threshold, an upstream Linguist PR
  will typically be held or closed as "too early / insufficient usage".
- In the meantime, `.gitattributes` marks `*.th` and `*.thea` as
  `linguist-detectable=true`, marks generated/vendored trees (`archive/**`,
  `build/**`, `*.ll`, `*.tbc`, `*.o`, `*.obj`), and includes a
  commented temporary fallback if you want GitHub web UI highlighting before
  upstream acceptance.

## Files Included in This Kit

| Path | Purpose |
| --- | --- |
| `editors/vscode/syntaxes/thea.tmLanguage.json` | MIT-licensed Oniguruma-compatible TextMate grammar (`source.thea`) |
| `editors/linguist/languages.yml.snippet` | Exact `Thea:` block for `lib/linguist/languages.yml` |
| `editors/linguist/samples/Thea/*.th` | 4 compiler-verified representative Thea v2 programs (classes/traits, ADTs/match, Metal compute, CUDA compute) |

## Step-by-Step Upstream Submission Checklist

1. **Publish the Grammar in a Public MIT-Licensed Repository**
   - Linguist consumes TextMate grammars as git submodules under
     `vendor/grammars/`.
   - Ensure `editors/vscode/syntaxes/thea.tmLanguage.json` (with an MIT
     `LICENSE` at repo root) is pushed to a public GitHub repository.

2. **Fork and Clone `github-linguist/linguist`**
   ```sh
   git clone https://github.com/<your-user>/linguist.git
   cd linguist
   bundle install
   ```

3. **Add the `Thea:` Entry to `lib/linguist/languages.yml`**
   - Insert `editors/linguist/languages.yml.snippet` in alphabetical order
     (between `Terra` and `Thrift`).
   - Do **not** manually pick a `language_id`; let Linguist's tooling or
     maintainers assign the next unique ID.

4. **Check `.th` Extension Collisions (`lib/linguist/heuristics.yml`)**
   - Run `git grep -n '"\.th"' lib/linguist/languages.yml`.
   - If another language also claims `.th`, add a clean disambiguation rule in
     `lib/linguist/heuristics.yml` (matching Thea syntax such as
     `^\s*(?:import\s+(?:metal|cuda|linalg|strings|json)\b|from\s+\w+\s+import\b|layout\s+class\b|no_alloc\s+)`).

5. **Register the TextMate Grammar Submodule**
   ```sh
   script/add-grammar https://github.com/<org>/<thea-grammar-repo>.git
   ```
   - Verify `grammars.yml` maps `editors/vscode/syntaxes/thea.tmLanguage.json`
     (or `syntaxes/thea.tmLanguage.json`) to `source.thea`.

6. **Copy Representative Samples**
   ```sh
   mkdir -p samples/Thea
   cp /path/to/thea/editors/linguist/samples/Thea/*.th samples/Thea/
   ```

7. **Regenerate Classifier Data & Run Full Linguist Validation**
   ```sh
   bundle exec rake samples
   bundle exec rake check_grammars
   bundle exec rake test
   ```
   Confirm `samples.json` updates cleanly, grammar compilation reports zero
   Oniguruma errors, and all heuristic/classifier tests pass.

8. **Open the PR Against `github-linguist/linguist`**
   - Link the public GitHub search proving adoption, link Thea's specification
     and compiler repository, and confirm all 4 samples compile cleanly with
     `thea check`.
