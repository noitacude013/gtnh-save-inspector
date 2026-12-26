# Privacy and sharing snapshots

The inspector never uploads anything and never modifies a world. Everything runs locally.

## What a snapshot can contain

- World name, dimension names and block coordinates
- Machine types and machine state (progress, run times, stored fluids, ...)
- Raw TileEntity NBT can include owner UUIDs, custom names and item data
- Reports and copied commands can include local paths, PIDs, coordinates and samples
- A `--history` file contains samples from before display filters and field selection
- Fingerprints can link snapshots from the same world seed, plugin source or omitted
  preview values. Treat them as identifying metadata when sharing files.

## Sharing a snapshot in a bug report

That is often exactly what a maintainer needs, but strip what you do not want public:

- Use `show --fields progress,max` or `scan --machine <type> --fields progress,max` to limit the displayed values.
- Check the file separately. `--out` snapshots and `--save` keep fields hidden on screen.
- Keep the GUI token and launch URL private.
- Remove or replace the world name if it is identifying.
- Review coordinates before posting: they reveal base layouts.
- `dump` output can contain owner UUIDs — do not post raw dumps without checking.

A useful minimal bug-report payload usually looks like:

```text
gtnh-inspect show --world ... --dim DIM --pos X,Y,Z --json
```

plus the game version (`GT 5.09.51.482`, pack `2.8.4`) and what you expected.
