# Security policy

**English** · [Türkçe](SECURITY.tr.md)

Boreas runs a service as root (`boreasd`), writes to laptop firmware interfaces, and can load a kernel
module (`boreas-smu`). Its GPU backends are firmware and cardwire. eBPF GPU switching uses the separately
installed official `cardwired` daemon over system D-Bus. A flaw in these paths can matter more than a
bug in an ordinary desktop app, so please report it privately.

## Supported versions

Only the latest release gets security fixes. If you run an older version, update first and check
whether the problem is still there.

## Reporting a vulnerability

Use GitHub's private form: [Report a vulnerability](../../security/advisories/new). Only you and the
maintainer can see the report.

Please do not open a public issue or discussion for a security problem.

Useful things to include:

- the Boreas version and how it was installed (`install.sh` or a package; `pacman -Q boreas` shows the
  packaged version)
- laptop model, distribution and kernel version (`uname -r`)
- what an attacker can do, and from which position (another local user, a process of the desktop
  user, a crafted file, the network)
- steps to reproduce, or a proof of concept

## What counts

For example:

- a way for a user outside the `wheel` group to change hardware settings through `boreasd` and its
  socket (`/run/boreas.sock`), or to run `boreas-setup` through pkexec
- running code or writing files as root through the installer, the in-app update or the service
- a way to make the kernel module read or write something it should not
- the in-app update installing something other than the published release

Fan, power or temperature settings that behave badly on a particular laptop are bugs, not security
problems: please use a normal [issue](../../issues/new/choose) for those.

## What happens next

You will get an answer as soon as the maintainer can. Once the problem is confirmed, the fix ships in
a new release and the advisory is published with it. Tell us if you want to be credited.
