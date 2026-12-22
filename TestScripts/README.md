# Local Linux VMAccess validation

Run from PowerShell 7.3+ on Windows, with Azure CLI signed in and an Ubuntu WSL
distribution containing `make`, `zip`, and `python3`:

```powershell
.\TestScripts\Test-VmAccessLinux.ps1
.\TestScripts\Test-VmAccessLinux.ps1 -Region centraluseuap -VmSize Standard_D2s_v5
.\TestScripts\Test-VmAccessLinux.ps1 -ValidateOnly
.\TestScripts\Test-VmAccessLinux.ps1 -TestCase password-reset,ssh-recovery -KeepResources
```

The signed-in subscription is used unless `-SubscriptionId` is supplied. The
identity needs resource creation and role-assignment permissions. Each run creates
a uniquely named, tagged, **billable** resource group. A new run checks that its
resource group does not already exist before creating it; a name collision or
failed existence check aborts without claiming or deleting the group.
Normally it is deleted and
deletion is verified, including after failures. `-KeepResources` preserves it for
investigation. Failure to collect diagnostics also preserves it rather than losing
the only copy of the logs. Inspect `resources.json` in the output directory and
delete retained groups when finished.

The harness uses the repository's `make init buildVMAccess` target under WSL.
Because VMAccess is interpreted Python, the build artifact is an extension ZIP,
not an ELF executable. The published extension is installed with an empty-settings
operation. CustomScript installs the ZIP over that handler, and all packaged files
are SHA256-checked after every subsequent VMAccess request. Handler automatic
upgrades are disabled. The VM is Ubuntu 22.04; this is not multi-distribution
certification.

No inbound NSG ports are opened and no runner-to-guest SSH connection is needed.
Storage uses Entra authentication, a private container, disabled shared keys and
anonymous access, and short-lived user-delegation SAS URLs in protected settings.
The VM has a Standard public IP for explicit outbound access, not inbound access.

## Scenarios

- `password-reset`: create an account, verify its hash and policy, reset its
  password and reject the previous password; check effective SSH password auth.
- `key-formats`: RSA, Ed25519, SSH2 and X509 PEM certificate conversion, exact keys,
  secure ownership (root or the target user), permissions and passwordless sudo.
- `key-rotation`: append keys and replace prior keys, including duplicate checks.
- `password-and-key`: combined credentials and password-required sudo.
- `sudo-preservation`: passwordless sudo toggling, empty-password handling,
  preservation of other users' sudo permissions across updates and removal.
  Sudo checks require an explicit all-commands grant with root run-as permission,
  in addition to probing whether sudo requires a password.
- `expiration`: future and expired account policy, plus key/password verification.
- `remove-user`: account, home, authorized keys and sudo-entry removal.
- `missing-credentials`: absent and empty passwords without OVF fallback keys.
- `provisioning-key-fallback`: preserve an existing test provisioning account's
  key during a credentialless update with key-backed OVF metadata. This does not
  assert that keys are copied from metadata to newly created accounts.
- `missing-username`: credentials without a username must preserve every
  pre-existing passwd/shadow/group/gshadow record and must not create regular or
  test accounts. Concurrent package installation may add non-login system
  accounts below the configured UID/GID minima; these are reported separately.
  Existing records remain strictly checked, including passwords and membership.
- `invalid-settings`: malformed SSH2/certificate, invalid expiration, system-user
  protection, conflicting removal options and mutually exclusive disk options.
- `ssh-recovery`: invalid SSH configuration, port-22 firewall recovery, restoration
  of an existing backup and default-config fallback when no backup exists.

Each case snapshots and restores SSH configuration, firewall, sudo configuration
and OVF metadata, removes test users, and verifies pre-existing account records
were not modified. A restoration failure aborts further tests on that VM.
Destructive disk check/repair, OS-disk corruption, reboot/reimage, and
distribution-specific SELinux/CoreOS paths are intentionally excluded: they are
not safe/relevant single-VM reusable scenarios. This checks local credential
state and sudo behavior, not end-to-end remote SSH authentication.

## Tracing and diagnostics

Long-running native commands emit 30-second heartbeats; ARM operations poll every
10 seconds. Traces include a run correlation ID, per-request client correlation
IDs, ARM response correlation/request IDs, deployment correlation IDs, and
storage response request IDs. Guest work carries its own correlation ID.

All execution is bounded by an independent 24-hour process watchdog, including
local file operations, diagnostics and cleanup. It terminates the worker process
tree if the overall deadline expires; Azure resources may remain in that case.
It also terminates a worker that produces no progress output for 10 minutes,
bounding otherwise synchronous local filesystem operations.
Native commands default to 5 minutes (token refresh: 2 minutes). Builds have a
20-minute Linux timeout plus a 10-second kill grace period, with a 20.5-minute
Windows watchdog. ARM requests allow at most 2 minutes per attempt. Timed-out
ARM GET requests are retried at most twice, with 5-second delays, within a shared
6.5-minute budget (also capped by the parent deadline). PUT and DELETE requests
are never replayed automatically, and non-timeout errors are not retried.
Provisioning has a shared 30-minute budget including requests and polling.
ARM tokens are refreshed five minutes before the actual expiry returned by Azure
CLI, rather than assuming a fresh token lifetime on each CLI call.
Storage commands allow 3 minutes per attempt within a shared 10-minute retry
budget. Each guest invocation runs under Linux `timeout` for 10 minutes with a
30-second kill grace period, covering Python I/O and subprocess descendants.
Diagnostics share a 15-minute budget; resource-group deletion shares a 20-minute
budget. Nested requests and sleeps respect the remaining parent/global budget.
Process termination and stream draining have bounded waits of at most 10 seconds.
Native invocation data is sent over redirected UTF-8 standard input, not through
temporary JSON files or the worker command line. Private build staging uses a
unique child of the protected results directory rather than the system Temp
directory, so normal Temp cleanup cannot remove state needed by a long run.
Private directory cleanup accepts an already absent working directory and logs
that condition. Other local cleanup errors remain failures, including with
`-ValidateOnly`, and are logged without replacing an earlier validation failure.
Trace writes and final results persistence are best-effort: failures are reported
without bypassing resource-group deletion or private-directory cleanup.

Run the offline timeout regression checks without creating Azure resources:

```powershell
.\TestScripts\Test-VmAccessLinux.Tests.ps1
```

Results default to `%LOCALAPPDATA%\VmAccessValidation\<timestamp>-<run-id>`.
Use `-OutputDirectory` to override. The directory is restricted to the current
Windows user, replacing any existing explicit or inherited access grants, and
contains `trace.log`, `results.json`, `resources.json`, the built
ZIP, and downloaded diagnostic archives. Passwords, bearer tokens and SAS values
are redacted from tracing. Guest archives can still contain sensitive diagnostics;
keep them private.
`results.json` is always an array, including `[]` when no cases have completed.

Every failing case triggers CustomScript log collection and a blob download to
the local output directory before guest state is restored. A final archive is
also collected. Archives include VMAccess/CustomScript logs and status, agent
logs, authentication/package-installation audit logs, service journals, and the
installed payload hash manifest. Runtime settings,
private keys and account-state snapshots are excluded.

`-TestCase` selects named cases for iteration; omitted cases are not reported as
passed. The complete default suite must be rerun after targeted fixes. Production
code is never changed by this harness.
