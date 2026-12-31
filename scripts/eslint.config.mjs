// Minimal flat-config lint for the frontend modules (static/*.js).
// Syntax + scopes only — no stylistic rules, no plugin configs.
// Run from the repo root: eslint --config scripts/eslint.config.mjs static/
// (flat-config base path is the cwd, so the files glob is root-relative.)
//
// FE-141: this is the only ESLint config. `static/eslint.config.mjs` was a
// copy that drifted from this one (it deep-imported globals out of
// scripts/node_modules, listed root-level *.js, and nothing referenced it —
// check_frontend.py and CI both point here), so it is gone. The old
// `no-unsanitized/method: 'off'` entry went with it: eslint-plugin-no-unsanitized
// is not a dependency in scripts/package.json, so the rule name resolved to
// nothing and turning it "off" documented a check that never ran.
import globals from 'globals';

export default [
  {
    files: ['static/**/*.js'],
    languageOptions: {
      ecmaVersion: 2022,
      sourceType: 'module',
      globals: {
        ...globals.browser,
        // AppState is a module-level binding imported by each file, but the
        // top-level entry (index.html) references it as a global after the
        // module graph loads, so keep it known here.
        AppState: 'readonly',
      },
    },
  },
  {
    // FE-141: static/worker.search.js is a classic dedicated worker — the app
    // builds it with `new Worker(url)` and the file has no import/export — so
    // it is a script in the worker global scope, not an ES module in the
    // window scope. Linting it as a module hid that difference.
    files: ['static/worker.search.js'],
    languageOptions: {
      ecmaVersion: 2022,
      sourceType: 'script',
      globals: { ...globals.worker },
    },
  },
];
