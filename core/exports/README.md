# Core export definitions

These files expose the same set of C ABI symbols. `tools/audit-abi.sh` checks
membership after normalizing the platform spelling and sorting the names.

- `minicronet.def` for Windows;
- `minicronet.exports` for macOS;
- `minicronet.lds` for ELF/Linux.

The public declarations remain solely in `core/abi/minicronet.h`. Any symbol
added here must first be added to that header, `minicronet-sys`, and the ABI
audit.
