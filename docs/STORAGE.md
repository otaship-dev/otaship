# Storage layout and backends

```
$EXPO_OTA_DATA_DIR/
  blobs/<md5><ext>                                   immutable, content-addressed assets
  updates/<runtime>/<channel>/index.json             active, previous, candidate, directive, history
  updates/<runtime>/<channel>/<group>/update.json    one registered update group
  updates/<runtime>/<channel>/.lock                  flock for read-modify-write of index.json
  tmp/                                               in-flight uploads (same filesystem as blobs/)
  telemetry.sqlite3, telemetry.secret                device telemetry (pseudonymous)
```

- Every name that becomes part of a path is validated against a strict allow-list
  (`validation.py`), and storage keys are checked segment by segment, so `..` or `/` can never
  reach the filesystem.
- JSON documents are written to a temp file in the same directory, `fsync`ed, then `os.replace`d
  over the target: readers see the old or the new document, never a partial one.
- Blobs are written to `tmp/`, verified (md5 = name, sha256 = declared hash), `fsync`ed and renamed
  into `blobs/`. A blob is never modified after it exists.
- All index changes (activate, stage, promote, abort, rollback, auto-rollback) happen under the
  per-channel `flock` and re-check the expected state inside the lock.

## Writing another backend

`storage.Storage` is a small protocol: blob methods (`has_blob`, `blob_path`, `read_blob`,
`new_upload_file`, `put_blob`) and metadata methods (`read_json`, `write_json`, `list_children`,
`lock`). For S3 / R2 / GCS, the usual split is:

- implement the blob methods against the object store (`blob_path` returns `None`, and the
  `/assets` route should then redirect to `EXPO_OTA_ASSET_BASE_URL`, or you serve assets straight
  from the bucket/CDN and never hit `/assets`);
- keep metadata on local disk (it is small), so `flock` and atomic renames keep working.

Pull requests for an object-store blob backend are welcome.
