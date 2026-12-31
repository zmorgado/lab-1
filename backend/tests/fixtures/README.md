# Test fixtures

Source files used by the AST tests (#20, #63). The `.txt` suffix keeps them
from being imported, collected or linted as part of the backend.

## Python fixtures (real upstream files, copied byte for byte)

| File | Source | License |
| --- | --- | --- |
| `cpython_bisect.py.txt` | CPython 3.12.8, `Lib/bisect.py` | PSF License |
| `cpython_textwrap.py.txt` | CPython 3.12.8, `Lib/textwrap.py` | PSF License |
| `cpython_numbers.py.txt` | CPython 3.12.8, `Lib/numbers.py` | PSF License |
| `cookiecutter_users_models.py.txt` | [cookiecutter/cookiecutter-django](https://github.com/cookiecutter/cookiecutter-django) @ `b8aaba5`, `{{cookiecutter.project_slug}}/{{cookiecutter.project_slug}}/users/models.py` | BSD-3-Clause |

Each one covers a case the tests need:

- **bisect**: four small top-level functions, a clean survivor set.
- **textwrap**: a class with methods, nested functions inside `indent`, and
  `_wrap_chunks`, which is far longer than any snippet worth comparing.
- **numbers**: abstract methods whose body is only a docstring or
  `raise NotImplementedError`.
- **cookiecutter**: a Jinja-templated `.py` file. GitHub indexes it as Python, but
  it does not parse as Python.

## TypeScript / TSX fixtures (#63)

Synthetic representative TypeScript/TSX fixtures authored offline for this
repository's test suite:

| File | Coverage |
| --- | --- |
| `ts_binary_search.ts.txt` | Exported functions and arrow functions, JSDoc comments, recursion, `async`/`await`, and generators |
| `ts_classes.ts.txt` | Decorated class, concrete methods, multiline arrow class field, nested helper (Criterion A), empty/comment-only/`throw new Error`/abstract stubs (Criterion C), and a long method (length pruning) |
| `ts_component.tsx.txt` | React `.tsx` component with JSX syntax (`.tsx` parser dispatch) |
| `ts_broken.ts.txt` | Invalid TypeScript syntax (`UnparseableSource`) |
