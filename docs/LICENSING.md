# Licensing and distribution

dsh-Blender-Amx is closed-source software. This document describes how licences are
generated, embedded and verified, and how a production build is produced and
distributed.

## Modes

| Mode | Trigger | Startup behaviour |
| --- | --- | --- |
| `dev` | `EMBEDDED_PUBLIC_KEY` empty in `core/licensing.mjs` | Licence gate disabled; useful for development and testing |
| `licensed` | valid token found and verified | Plugin starts, route reports `license.mode = "licensed"` |
| `unlicensed` | production build, no token or invalid token | Plugin throws at start unless `licenseStrict: false` is configured |

## Token format

```
AMX1.<base64url(payload JSON)>.<base64url(Ed25519 signature)>
```

Payload fields (all optional except `v`, `id`, `issuedAt`):

| Field | Meaning |
| --- | --- |
| `v` | token format version (1) |
| `id` | licence id |
| `customer` | customer name or email |
| `plan` | plan name (`solo`, `studio`, `pro`) |
| `issuedAt` | issue time (ms) |
| `expiresAt` | expiry time (ms) |
| `machine` | machine fingerprint the token is bound to |
| `features` | array of feature ids |

The signature covers the exact base64url payload segment, so any modification
invalidates the token.

## Machine fingerprint

`machineFingerprint()` hashes `hostname|platform|arch|user` with SHA-256 and
returns `fp-<first 12 hex chars>`. Machine-bound licences compare this value at
startup; re-imaging or renaming a machine may require a new token.

## Producing a release build

1. Generate a key pair once and keep the private key offline:

   ```bash
   node tools/license-gen.mjs keygen --out-dir .keys
   ```

2. Paste `public-raw.txt` (or the PEM) into `EMBEDDED_PUBLIC_KEY` in
   `core/licensing.mjs`. The build then reports
   `licensePublicKeyEmbedded: true` in `BUILD_INFO.json`.

3. Issue tokens for customers:

   ```bash
   node tools/license-gen.mjs issue --key .keys/private.pem \
     --customer "Acme" --plan studio --days 365 --machine auto --out acme.license
   ```

4. Verify a token locally:

   ```bash
   node tools/license-gen.mjs verify --token acme.license --json
   node core/cli.mjs license --json
   ```

5. Build and publish:

   ```bash
   node tools/build-dist.mjs          # dist/dsh-blender-amx-<version>.zip
   node tools/publish.mjs             # private GitHub repository + release
   ```

## Distribution boundary

- Only `dist/dsh-blender-amx-<version>.zip` is distributed. It contains the add-on,
  engine, adapter, docs and licence tooling, plus `BUILD_INFO.json`.
- The zip never contains private keys or credentials; `tools/build-dist.mjs`
  scans the payload and fails on private keys, GitHub tokens, Open Cloud keys
  and AWS-style keys.
- Releases are published to a private repository. Customers receive the archive
  and a licence token; they do not receive source or commit history.
- Blender is not redistributed: dsh-Blender-Amx launches the user's own Blender
  installation through its Python API.
