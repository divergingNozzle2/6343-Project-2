"""
Constraint analysis  <->  Aviary mission analysis iteration.

Each iteration:
  1. Recalculate the constraint workbook and find the design point automatically
     (lowest T_SL/W_TO on the upper envelope of all constraint curves, left of the
     landing W/S limit).
  2. Write the design point into the workbook (C7, C8) and pass it to the Aviary script.
  3. Run the Aviary mission analysis (sizing at that W/S and T/W).
  4. Read the mission mass history, compute beta = mass / W_TO at each flight
     condition, and write the betas into the workbook.
  5. Repeat until the design point and the betas stop changing.

Usage (from the folder that holds the workbook):
    python ca_iterate.py
    python ca_iterate.py --max-iter 8 --backend excel
Options are at the top of this file (CONFIG) and on the command line (--help).

Backends:
  excel        Drives Microsoft Excel through xlwings (Windows/macOS, Excel installed).
               Edits the real workbook in place, so the chart updates. pip install xlwings
  libreoffice  Headless LibreOffice recalculation on a COPY of the workbook
               (the original is never modified; charts are not kept in the copy).
"""
import argparse, csv, json, os, shutil, subprocess, sys, time
from pathlib import Path
import numpy as np

# ----------------------------------------------------------------------------- CONFIG
WORKBOOK      = 'constraintAnalysis.xlsx'
SHEET         = 'Regional Performance Constraint'
AVIARY_SCRIPT = 'RegionalJetModel/RegionalJetBaseline.py'
RESULTS_JSON  = 'aviary_results.json'      # written by the Aviary script each run
HISTORY_CSV   = 'ca_iteration_history.csv'  # one row per iteration, for the MDD

DESIGN_WS_CELL = 'C7'    # W_TO/S of the plotted design point
DESIGN_TW_CELL = 'C8'    # T_SL/W_TO of the plotted design point
FIRST_ROW, LAST_ROW = 3, 14502

# Constraint curves as (name, W/S column, T/W column), as plotted on the chart.
CURVES = [
    ('Sustained Turn',  'P',  'Q'),
    ('Phase 2: Climb 1', 'T', 'U'),
    ('Phase 3: Climb 2', 'X', 'Y'),
    ('Phase 4: Cruise',  'AA', 'AB'),
    ('Phase 5: Climb 3', 'AD', 'AE'),
    ('Phase 6: Cruise 2', 'AH', 'AI'),
    ('Phase 7: Descent', 'AK', 'AL'),
    ('Phase 8: Cruise 3', 'AQ', 'AR'),
    ('Phase 9: Loiter',  'AN', 'AO'),
]
TAKEOFF = ('Phase 1: Takeoff', 'N', 'J')   # W/S is computed from T/W (N from J)
LANDING_WS_CELL = 'AX3'                     # vertical landing limit on W/S
EXCLUDE = []          # constraint names to leave out of the envelope, e.g. ['Phase 7: Descent']
WS_MIN = 10.0         # ignore the envelope below this W/S (curves blow up near zero)
TW_MARGIN = 0.0       # e.g. 0.02 puts the design point 2 % above the envelope

# Where each workbook beta cell takes its value from the Aviary mission.
#   (aviary phase, 'start' | 'end' | ('altitude', ft))
# 'start' = beta at the first point of that phase (heaviest, conservative).
BETAS = {
    'Phase 1: Takeoff':   ('C23',  ('climb1', 'start')),
    'Sustained Turn':     ('E36',  ('cruise1', 'start')),
    'Phase 2: Climb 1':   ('E48',  ('climb1', 'start')),
    'Phase 3: Climb 2':   ('E62',  ('climb1', ('altitude', 10000.0))),
    'Phase 4: Cruise':    ('E77',  ('cruise1', 'start')),
    'Phase 5: Climb 3':   ('E87',  ('climb2', 'start')),
    'Phase 6: Cruise 2':  ('E100', ('cruise2', 'start')),
    'Phase 7: Descent':   ('E111', ('descent1', 'start')),
    'Phase 8: Cruise 3':  ('E127', ('res_cruise', 'start')),
    'Phase 9: Loiter':    ('E138', ('res_hold', 'start')),
    'Phase 10: Landing':  ('E149', ('res_hold', 'end')),
}

# Design-point history: table written into the workbook (columns BA:BF, header in row 2),
# shown on the chart as a numbered series, and plotted to a PNG.
HISTORY_COLS = ['BA', 'BB', 'BC', 'BD', 'BE', 'BF']   # iteration, W/S, T/W, governing, W_TO, S
HISTORY_FIRST_ROW = 3
HISTORY_SERIES_NAME = 'Design point history'
HISTORY_PNG = 'ca_design_points.png'

TOL_WS, TOL_TW, TOL_BETA = 0.10, 0.001, 0.001   # convergence tolerances
RELAX = 1.0           # 0 < RELAX <= 1; use ~0.5 if the design point oscillates
# ------------------------------------------------------------------------------------


def col_range(col):
    return f'{col}{FIRST_ROW}:{col}{LAST_ROW}'


def to_array(values):
    out = []
    for v in values:
        try:
            out.append(float(v))
        except (TypeError, ValueError):
            out.append(np.nan)          # blanks and Excel errors (#NUM!, #REF!)
    return np.array(out)


# ------------------------------------------------------------------ workbook backends
class ExcelBackend:
    """Microsoft Excel through xlwings: edits the real file, keeps the chart."""

    def __init__(self, path):
        import xlwings as xw
        self.app = xw.App(visible=False, add_book=False)
        self.app.display_alerts = False
        self.book = self.app.books.open(str(path), update_links=False)
        self.sheet = self.book.sheets[SHEET]

    def write(self, cells):
        for cell, value in cells.items():
            self.sheet[cell].value = value
        self.app.calculate()

    def clear(self, rng):
        self.sheet.range(rng).clear_contents()

    def update_history_series(self, n):
        """Add/refresh a numbered 'Design point history' series on the sheet's chart."""
        try:
            chart = self.sheet.charts[0]
            ch = chart.api[1] if isinstance(chart.api, tuple) else chart.api
            sc = ch.SeriesCollection()
            s = None
            for i in range(1, sc.Count + 1):
                if sc.Item(i).Name == HISTORY_SERIES_NAME:
                    s = sc.Item(i)
            if s is None:
                s = sc.NewSeries()
                s.Name = HISTORY_SERIES_NAME
                s.ChartType = 74                 # xlXYScatterLines
                s.MarkerStyle = 2                # diamond
                s.MarkerSize = 8
                s.Format.Line.DashStyle = 4      # dash
            last = HISTORY_FIRST_ROW + n - 1
            s.XValues = self.sheet.range(f'{HISTORY_COLS[1]}{HISTORY_FIRST_ROW}:{HISTORY_COLS[1]}{last}').api
            s.Values = self.sheet.range(f'{HISTORY_COLS[2]}{HISTORY_FIRST_ROW}:{HISTORY_COLS[2]}{last}').api
            for i in range(1, n + 1):
                p = s.Points(i)
                p.HasDataLabel = True
                p.DataLabel.Text = str(i)
        except Exception as err:   # chart editing is Windows-Excel only; the table still works
            print(f'   (could not update the chart series: {err}. Add it by hand: Select Data -> '
                  f'Add, X = column {HISTORY_COLS[1]}, Y = column {HISTORY_COLS[2]})')

    def read_column(self, col):
        return to_array(self.sheet.range(col_range(col)).value)

    def read_cell(self, cell):
        return to_array([self.sheet[cell].value])[0]

    def save(self):
        self.book.save()

    def close(self):
        self.book.close()
        self.app.quit()


class LibreOfficeBackend:
    """Headless LibreOffice. Works on a copy; never modifies the original workbook."""

    def __init__(self, path):
        import openpyxl  # noqa: F401
        self.src = Path(path)
        self.work = self.src.with_name(self.src.stem + '_ca_iterate.xlsx')
        shutil.copy(self.src, self.work)
        self.profile = Path.cwd() / '.lo_profile'
        self._force_recalc_profile()
        self.values = None
        self._recalc()

    def _force_recalc_profile(self):
        user = self.profile / 'user'
        user.mkdir(parents=True, exist_ok=True)
        (user / 'registrymodifications.xcu').write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<oor:items xmlns:oor="http://openoffice.org/2001/registry" '
            'xmlns:xs="http://www.w3.org/2001/XMLSchema" '
            'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n'
            '<item oor:path="/org.openoffice.Office.Calc/Formula/Load">'
            '<prop oor:name="OOXMLRecalcMode" oor:op="fuse"><value>0</value></prop></item>\n'
            '</oor:items>\n')

    def _recalc(self):
        import openpyxl
        outdir = self.work.parent / '_lo_out'
        outdir.mkdir(exist_ok=True)
        soffice = shutil.which('soffice') or shutil.which('libreoffice')
        if not soffice:
            sys.exit('LibreOffice (soffice) not found; use --backend excel')
        subprocess.run([soffice, f'-env:UserInstallation={self.profile.as_uri()}',
                        '--headless', '--calc', '--convert-to', 'xlsx',
                        '--outdir', str(outdir), str(self.work)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wb = openpyxl.load_workbook(outdir / self.work.name, data_only=True)
        self.values = wb[SHEET]

    def write(self, cells):
        import openpyxl
        wb = openpyxl.load_workbook(self.work)
        for cell, value in cells.items():
            wb[SHEET][cell].value = value
        wb.save(self.work)
        self._recalc()

    def clear(self, rng):
        import openpyxl
        wb = openpyxl.load_workbook(self.work)
        for row in wb[SHEET][rng]:
            for c in row:
                c.value = None
        wb.save(self.work)

    def update_history_series(self, n):
        pass   # no chart in the LibreOffice copy; see the table and the PNG

    def read_column(self, col):
        return to_array([c[0].value for c in self.values[col_range(col)]])

    def read_cell(self, cell):
        return to_array([self.values[cell].value])[0]

    def save(self):
        print(f'   (LibreOffice backend: results are in {self.work.name}; '
              f'{self.src.name} was not modified)')

    def close(self):
        pass


# ------------------------------------------------------------------ design point
def find_design_point(wb):
    landing_ws = wb.read_cell(LANDING_WS_CELL)
    curves = {}
    for name, ws_col, tw_col in CURVES:
        if name in EXCLUDE:
            continue
        ws, tw = wb.read_column(ws_col), wb.read_column(tw_col)
        ok = np.isfinite(ws) & np.isfinite(tw)
        if not ok.any():
            print(f'   WARNING: "{name}" has no valid values (Excel errors?); left out')
            continue
        curves[name] = (ws[ok], tw[ok])

    grid = np.arange(WS_MIN, landing_ws + 1e-9, 0.05)
    required = {}
    for name, (ws, tw) in curves.items():
        order = np.argsort(ws)
        required[name] = np.interp(grid, ws[order], tw[order], left=np.nan, right=np.nan)

    if TAKEOFF[0] not in EXCLUDE:
        ws_to, tw_to = wb.read_column(TAKEOFF[1]), wb.read_column(TAKEOFF[2])
        ok = np.isfinite(ws_to) & np.isfinite(tw_to) & (ws_to > 0)
        if ok.any():
            # takeoff gives W/S for each T/W; invert to T/W needed at each W/S
            order = np.argsort(ws_to[ok])
            required[TAKEOFF[0]] = np.interp(grid, ws_to[ok][order], tw_to[ok][order],
                                             left=np.nan, right=np.nan)
        else:
            print('   WARNING: takeoff curve has no valid values; left out')

    names = list(required)
    stack = np.vstack([required[n] for n in names])
    envelope = np.nanmax(stack, axis=0)
    i = int(np.nanargmin(envelope))
    governing = names[int(np.nanargmax(stack[:, i]))]
    curves_for_plot = dict(grid=grid, required=required, envelope=envelope)
    return float(grid[i]), float(envelope[i] * (1 + TW_MARGIN)), governing, float(landing_ws), curves_for_plot


def plot_history(curves, landing_ws, points, path):
    """Constraint curves, feasible region and every iteration's design point, numbered."""
    try:
        import matplotlib
        matplotlib.use('Agg')
        import matplotlib.pyplot as plt
    except ImportError:
        print('   (matplotlib not installed; skipping the design-point plot)')
        return
    grid, env = curves['grid'], curves['envelope']
    fig, ax = plt.subplots(figsize=(10, 6.5))
    for name, tw in curves['required'].items():
        ax.plot(grid, tw, lw=1.2, label=name)
    ax.axvline(landing_ws, color='k', ls='-.', lw=1.2, label='Phase 10: Landing')
    ax.fill_between(grid, env, 0.7, color='tab:green', alpha=0.08, label='Feasible region')
    ws = [p['WS'] for p in points]
    tw = [p['TW'] for p in points]
    ax.plot(ws, tw, 'k--', lw=0.8, alpha=0.6)
    ax.scatter(ws[:-1], tw[:-1], s=40, color='0.4', zorder=5)
    ax.scatter(ws[-1:], tw[-1:], s=140, marker='*', color='crimson', zorder=6,
               label=f'Latest design point ({ws[-1]:.2f}, {tw[-1]:.4f})')
    labels = {}   # points at the same spot share one label, e.g. "2, 3"
    for p in points:
        key = (round(p['WS'], 1), round(p['TW'], 3))
        labels.setdefault(key, [p['WS'], p['TW'], []])[2].append(str(p['iteration']))
    for k, (x, y, its) in enumerate(labels.values()):
        ax.annotate(f"#{', '.join(its)}", (x, y), textcoords='offset points',
                    xytext=(28, 22 - 16 * (k % 4)), fontsize=9, fontweight='bold',
                    arrowprops=dict(arrowstyle='-', lw=0.6, color='0.3'))
    ax.set_xlim(0, 150)
    ax.set_ylim(0, 0.7)
    ax.set_xlabel('Wing Loading $W_{TO}/S$ (lb/ft$^2$)')
    ax.set_ylabel('Thrust Loading $T_{SL}/W_{TO}$')
    ax.set_title('Constraint diagram: design point by iteration')
    ax.grid(alpha=0.3)
    ax.legend(fontsize=8, loc='upper left', bbox_to_anchor=(1.01, 1))
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


# ------------------------------------------------------------------ Aviary run
def run_aviary(ws, tw, results_path):
    if results_path.exists():
        results_path.unlink()
    env = dict(os.environ, WS_DESIGN=f'{ws:.6f}', TW_DESIGN=f'{tw:.6f}',
               AVIARY_RESULTS_JSON=str(results_path.resolve()))
    t0 = time.time()
    proc = subprocess.run([sys.executable, AVIARY_SCRIPT], env=env)
    print(f'   Aviary finished in {(time.time() - t0) / 60:.1f} min (exit code {proc.returncode})')
    if not results_path.exists():
        sys.exit('Aviary did not write its results file; see its output above.')
    return json.loads(results_path.read_text())


def beta_from(res, spec):
    phase, where = spec
    ph = res['phases'][phase]
    m, h = np.array(ph['mass_lbm']), np.array(ph['altitude_ft'])
    if where == 'start':
        mass = m[0]
    elif where == 'end':
        mass = m[-1]
    else:                                   # ('altitude', value)
        target = where[1]
        if not (min(h) <= target <= max(h)):
            raise ValueError(f'{target} ft is outside {phase} ({min(h):.0f}-{max(h):.0f} ft)')
        order = np.argsort(h)
        mass = np.interp(target, h[order], m[order])
    return mass / res['gross_mass_lbm']


# ------------------------------------------------------------------ main loop
def main():
    global RELAX
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--workbook', default=WORKBOOK)
    ap.add_argument('--backend', choices=['excel', 'libreoffice'],
                    default='excel' if os.name == 'nt' or sys.platform == 'darwin' else 'libreoffice')
    ap.add_argument('--max-iter', type=int, default=8)
    ap.add_argument('--relax', type=float, default=RELAX)
    args = ap.parse_args()
    RELAX = args.relax

    wb = (ExcelBackend if args.backend == 'excel' else LibreOfficeBackend)(Path(args.workbook).resolve())
    results_path = Path(RESULTS_JSON)
    history = []
    points = []          # design point of every iteration
    ws = tw = None

    # start a fresh history table in the workbook
    hdr = ['Iteration', 'WTO/S (lb/ft2)', 'TSL/WTO', 'Governing constraint', 'WTO (lbm)', 'S (ft2)']
    wb.clear(f'{HISTORY_COLS[0]}{HISTORY_FIRST_ROW}:{HISTORY_COLS[-1]}{HISTORY_FIRST_ROW + 200}')
    wb.write({f'{HISTORY_COLS[0]}{HISTORY_FIRST_ROW - 2}': HISTORY_SERIES_NAME,
              **{f'{c}{HISTORY_FIRST_ROW - 1}': h for c, h in zip(HISTORY_COLS, hdr)}})
    try:
        for it in range(1, args.max_iter + 1):
            print(f'\n=== Iteration {it} ===')
            ws_new, tw_new, governing, landing_ws, curves = find_design_point(wb)
            if ws is not None and RELAX < 1:
                ws_new = ws + RELAX * (ws_new - ws)
                tw_new = tw + RELAX * (tw_new - tw)
            print(f'   design point: W/S = {ws_new:.3f} lbf/ft^2, T/W = {tw_new:.4f} '
                  f'(governed by {governing}; landing limit W/S = {landing_ws:.2f})')
            moved = ws is None or abs(ws_new - ws) > TOL_WS or abs(tw_new - tw) > TOL_TW
            ws, tw = ws_new, tw_new
            wb.write({DESIGN_WS_CELL: float(ws), DESIGN_TW_CELL: float(tw)})

            res = run_aviary(ws, tw, results_path)
            if not res.get('success', True):
                print('   WARNING: the Aviary optimizer did not report success; '
                      'betas from this run may be unreliable.')
            print(f"   W_TO = {res['gross_mass_lbm']:,.1f} lbm, achieved W/S = "
                  f"{res['wing_loading']:.3f}, T/W = {res['thrust_to_weight']:.4f}")

            betas, changes = {}, []
            for name, (cell, spec) in BETAS.items():
                new = beta_from(res, spec)
                old = wb.read_cell(cell)
                betas[name] = new
                changes.append(abs(new - old) if np.isfinite(old) else 1.0)
                print(f'   {name:20s} {cell:5s} beta {old:.4f} -> {new:.4f}')
            wb.write({cell: float(betas[name]) for name, (cell, _) in BETAS.items()})

            # design-point history: workbook table, chart series, PNG
            points.append({'iteration': it, 'WS': ws, 'TW': tw, 'governing': governing,
                           'W_TO': res['gross_mass_lbm'], 'S': res['wing_area_ft2']})
            r = HISTORY_FIRST_ROW + it - 1
            wb.write(dict(zip([f'{c}{r}' for c in HISTORY_COLS],
                              [it, round(ws, 4), round(tw, 5), governing,
                               round(res['gross_mass_lbm'], 1), round(res['wing_area_ft2'], 2)])))
            wb.update_history_series(len(points))
            plot_history(curves, landing_ws, points, HISTORY_PNG)
            print('   design points so far: ' +
                  ', '.join(f"#{p['iteration']} ({p['WS']:.2f}, {p['TW']:.4f})" for p in points))
            wb.save()

            history.append({'iteration': it, 'WS': round(ws, 4), 'TW': round(tw, 5),
                            'governing': governing, 'W_TO_lbm': round(res['gross_mass_lbm'], 1),
                            'wing_area_ft2': round(res['wing_area_ft2'], 2),
                            'sls_thrust_total_lbf': round(res['total_sls_thrust_lbf'], 1),
                            'aviary_success': res.get('success'),
                            **{f'beta {n}': round(b, 5) for n, b in betas.items()}})
            with open(HISTORY_CSV, 'w', newline='') as f:
                w = csv.DictWriter(f, fieldnames=list(history[0]))
                w.writeheader(); w.writerows(history)

            if not moved and max(changes) < TOL_BETA:
                print(f'\nConverged after {it} iterations: W/S = {ws:.3f}, T/W = {tw:.4f}, '
                      f"W_TO = {res['gross_mass_lbm']:,.1f} lbm")
                break
        else:
            print(f'\nStopped after {args.max_iter} iterations without meeting the tolerances; '
                  f'see {HISTORY_CSV}. Try --relax 0.5 if the point oscillates.')
    finally:
        wb.close()


if __name__ == '__main__':
    main()
