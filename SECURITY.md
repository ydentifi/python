# Security

## Reporting a vulnerability

Vulnerabilities are to be reported to [security@ydentifi.io](mailto:security@ydentifi.io); for reference, see our [security policy](https://ydentifi.io/legal/security).

## Scan results for v0.2.1

Scanned on 17 December 2026, against the advisory databases of that day.

| Scan | Tool | Result |
|---|---|---|
| Vulnerabilities in the dependencies | [OSV-Scanner](https://google.github.io/osv-scanner/) v2.6.0 · [OSV.dev](https://osv.dev) | 🟢 No issues found in 7 packages |
| Licences of the dependencies | [SBOM](security/sbom.cdx.json) | 🟢 7 packages: Apache-2.0 (2), BSD-3-Clause (2), Apache-2.0 OR BSD-3-Clause (1), MIT-0 (1), PSF-2.0 (1) |
| Secrets in the published files | [betterleaks](https://github.com/betterleaks/betterleaks) v1.9.0 | 🟢 No leaks found |
| Static analysis | [Ruff](https://docs.astral.sh/ruff/) 0.17.6 · [flake8-bandit rules (S)](https://docs.astral.sh/ruff/rules/#flake8-bandit-s) | 🟢 All checks passed |

🟢 Nothing found · 🟡 Found, and does not affect this release: the [VEX](security/vex.openvex.json) states why · 🔴 Found, and affects this release

## Files

- [`security/sbom.cdx.json`](security/sbom.cdx.json): the dependencies and their licences, as a CycloneDX 1.5 SBOM.
- [`security/vex.openvex.json`](security/vex.openvex.json): each known vulnerability found in a dependency, with why it does or does not affect this release, as OpenVEX. This release has none.
- [`security/security-record.json`](security/security-record.json): the table above, as JSON. Its `digest` identifies the files the scans ran on: every file of this release except `SECURITY.md` and `security/`, which were written after the scans. It is not the hash of any download: the files are verified with the signed tag, as below, and the wheel and the sdist with the SHA-256 that PyPI shows for each.

## Verifying this release

The tag `v0.2.1` is signed with Ydentifi's publishing key, which GitHub publishes for the account `ydentifi-engineering`. The signature covers this file and `security/`.

```sh
git clone --branch v0.2.1 https://github.com/ydentifi/python ydentifi-python && cd ydentifi-python
curl -s https://api.github.com/users/ydentifi-engineering/ssh_signing_keys \
  | jq -r '.[] | "engineering@ydentifi.io " + .key' > ../allowed_signers
git -c gpg.ssh.allowedSignersFile=../allowed_signers verify-tag v0.2.1
```

A valid signature prints `Good "git" signature for engineering@ydentifi.io`.

The vulnerability scan runs again, against the current database, on the SBOM in the same checkout, with the OSV-Scanner v2.6.0 binary from its [releases](https://github.com/google/osv-scanner/releases):

```sh
osv-scanner scan source -L security/sbom.cdx.json
```

or with Go:

```sh
go run github.com/google/osv-scanner/v2/cmd/osv-scanner@v2.6.0 scan source -L security/sbom.cdx.json
```
