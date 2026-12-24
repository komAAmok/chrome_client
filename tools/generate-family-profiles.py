#!/usr/bin/env python3
"""Generate the independent family registry from six captures per protocol."""
from family_profiles import HEADER, generate, load_cells

if __name__ == '__main__':
    cells = load_cells()
    HEADER.write_text(generate(cells))
    print('generated %d family/platform cells' % len(cells))
