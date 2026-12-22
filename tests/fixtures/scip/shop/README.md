# SCIP fixture

`index.scip` was written by scip-python 0.6.8 for the `shop` package beside it:

```sh
scip-python index . --project-name shop --project-version 1.0.0 --output index.scip
```

`tests/test_scip.py` reads it. Edit the sources and the index no longer matches
them: regenerate it with the command above, run from a neutral directory such as
`/tmp/skyhook-scip-fixture/shop`, since the index records that directory.
