# Fedora: boreas_smu through akmods

With Secure Boot on, the kernel loads `boreas_smu` only if it is signed with a key enrolled in MOK.
akmods builds the module for each kernel and signs it with its own key. Use this instead of the
DKMS step in `install.sh`.

Run these from the root of the repository:

```bash
sudo dnf install rpmdevtools kmodtool akmods
rpmdev-setuptree
tar -czf ~/rpmbuild/SOURCES/boreas-smu-1.tar.gz smu/boreas_smu.c smu/Makefile smu/README.md
cp packaging/fedora/boreas-smu-kmod.spec ~/rpmbuild/SPECS/
rpmbuild -bb ~/rpmbuild/SPECS/boreas-smu-kmod.spec
sudo dnf install ~/rpmbuild/RPMS/x86_64/akmod-boreas-smu*.rpm ~/rpmbuild/RPMS/x86_64/boreas-smu-kmod-common*.rpm
sudo akmods --force --kernels "$(uname -r)"
```

If akmods' key is not enrolled yet, enroll it once and reboot:

```bash
sudo mokutil --import /etc/pki/akmods/certs/public_key.der
```

The package loads the module at boot. Then run `sudo ./install.sh`: it uses the module that akmods
installed and does not rebuild it. Check it with `journalctl -k -g boreas_smu`.

Tested on a TUF A15 FA506QM (Ryzen 9 5900HX), Fedora 45, kernel 7.3.6.
