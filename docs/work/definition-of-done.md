# Definition of done

A story is not Done until every box is checked and every acceptance criterion is checked.

- [ ] All acceptance criteria verified against the real deploy glue (not just unit tests).
- [ ] `python3 -m py_compile` passes on every touched script.
- [ ] `deploy/tests/test_glue.py` passes (or the reason it cannot run is reported).
- [ ] Docs under `deploy/docs/` updated when behavior or env knobs change.
- [ ] Item file status updated to Done and README.md index reflects it.
