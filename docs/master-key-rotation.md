# Rotating `lumen_encryption_key`

`lumen.scripts.rotate_master_key` re-encrypts everything stored under Lumen's master key and recomputes the
digests keyed with it. It is an offline procedure: Lumen is down from step 2 until step 6.

Re-encryption does not make leaked data safe. If someone may hold both the old key and a copy of the databases,
also reissue the provider keys, MCP headers and OAuth tokens stored in Lumen.

## Before you start

- Use the **same image and configuration** as the stopped services. Another version or configuration makes route
  digests `unverified`, and waiting runs then fail with "configuration changed".
- Put each key in its own `0600` file. Generate the new one with `openssl rand -hex 32`. Do not pass keys through
  the environment of a container: `docker inspect` shows them.
- Connect **directly to one Galera node, not through ProxySQL**. The session list and the lock used by the tool only
  cover the node it is connected to, so it cannot see writers on other nodes.
- Afterglow, Drover and Waygate may use the same key value. This tool converts only Lumen. Check the deployment, and
  plan all of them together if the value is shared.

## Procedure

1. Run `--check` and resolve everything it reports.
2. Stop every API, worker, controller and guest on every host. Confirm this outside the tool, then wait more than
   2 minutes for heartbeats and leases to expire.
3. Back up MariaDB, the checkpoint database and the memory index, and confirm that the backups can be read.
4. Convert. Galera requires `--commit-per-batch`:

   ```
   python -m lumen.scripts.rotate_master_key --apply --writers-stopped --commit-per-batch \
     --old-key-file /run/rot/old --new-key-file /run/rot/new --database-url-file /run/rot/db
   ```

5. Run `--verify` with the same files. Continue only if `ok` is true, `totals.old_key` is 0 and
   `keys.service_configuration` is still `old`. If it says `new` here, the key files are swapped.
6. Put the new key into the deployment configuration, start the services, and open an old conversation.
7. Keep the old key and the backups until the services are confirmed, then destroy them. Backups taken before the
   rotation can still be read with the old key.

`keys.old` and `keys.new` are fingerprints that are safe to print. They must be the same in every step.

## Results that need a decision

| Output | Meaning |
|---|---|
| "the old key is not the one in the service configuration" | Wrong or swapped files, or the wrong configuration. |
| "nothing is under the old key" | Swapped files, or already finished. Use `--resume` only for the latter. |
| `failures` | Rows neither key opens. Investigate; `--allow-undecryptable-file` leaves the listed rows untouched. |
| `unverified` | Digests that match neither key. They are never re-signed and do **not** stop `--apply`. Finished runs are harmless; review waiting runs, batch items and approvals first. |
| `uncovered` | Key-bound data the tool does not know. Do not continue without reviewing it. |

## Interruption and rollback

- **Interrupted `--apply`:** the databases can be half converted, and **no service may start on either key**. Run the
  same command again; it continues where it stopped.
- **Rollback:** stop the services, swap the two key files and run `--apply --rollback --writers-stopped
  --commit-per-batch`, then `--verify --rollback`, then restore the old key in the configuration. Data written after
  the switch is kept. This makes the old, possibly leaked key current again.
- Open conversation-list cursors become invalid; clients start again from the first page.
