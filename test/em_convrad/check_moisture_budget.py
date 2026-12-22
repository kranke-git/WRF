"""Run serial, doubly periodic vapor-budget checks. Requires numpy and netCDF4.

Usage: python check_moisture_budget.py /path/to/new/results-directory
Build em_convrad first, with ideal.exe and wrf.exe in main/.
"""
import argparse
from pathlib import Path
import re
import subprocess

from netCDF4 import Dataset
import numpy as np


CASE = Path(__file__).resolve().parent
WRF = CASE.parents[1]
DT = 5
STEPS_PER_MINUTE = 60 // DT


def run(executable, directory):
    with (directory / (executable + ".log")).open("w") as log:
        subprocess.run([WRF / "main" / (executable + ".exe")], cwd=directory,
                       stdout=log, stderr=subprocess.STDOUT, check=True)
    if "SUCCESS COMPLETE" not in Path(log.name).read_text():
        raise RuntimeError(f"{executable} failed in {directory}")


def setup(directory, case):
    directory.mkdir()
    for path in (WRF / "run").iterdir():
        if path.is_file() and path.name not in {"namelist.input", "input_sounding"}:
            (directory / path.name).symlink_to(path)
    (directory / "input_sounding").symlink_to(CASE / "input_sounding")
    settings = dict(run_hours=0, run_minutes=2, history_interval=1, time_step=DT,
                    e_we=31, e_sn=31)
    transport = case in {"positive", "original"}
    if transport:
        settings.update(ra_lw_physics=0, ra_sw_physics=0, sf_sfclay_physics=0,
                        sf_surface_physics=0, bl_pbl_physics=0, km_opt=1, bucket_J=-1)
    text = (CASE / "namelist.input").read_text()
    for field, value in settings.items():
        text, count = re.subn(r"(?m)^(\s*" + field + r"\s*=)[^\n]*",
                              lambda m: f"{m[1]} {value},", text)
        if count != 1:
            raise ValueError(f"Expected one namelist entry for {field}")
    text = text.replace("&physics", "&physics\n acc_phy_tend=1,")
    if case == "original":
        text = text.replace("&dynamics", "&dynamics\n moist_adv_opt=0,")
    text = text.replace("&time_control", """&time_control
 auxhist7_interval_s=5, frames_per_auxhist7=1000, io_form_auxhist7=2,
 auxhist7_outname='step_d<domain>_<date>', iofields_filename='budget_fields.txt',
 ignore_iofields_warning=.false.,""")
    (directory / "namelist.input").write_text(text)
    (directory / "budget_fields.txt").write_text("+:h:7:QVAPOR,MU,MUB,RQVFTEN,QFX\n")
    run("ideal", directory)
    with Dataset(directory / "wrfinput_d01", "r+") as f:
        if transport:
            vapor = f["QVAPOR"][0]
            phase = 2 * np.pi * np.arange(vapor.shape[-1]) / vapor.shape[-1]
            f["QVAPOR"][0] = vapor * (0.45 + 0.15 * np.cos(phase))
        if case == "rain":
            f["QRAIN"][0, :3] = 0.0003
    run("wrf", directory)


def get(dataset, name):
    return np.asarray(dataset[name][:], dtype=np.float64)


def rms(field):
    return np.sqrt(np.mean(field ** 2))


def check(directory, case):
    with Dataset(next(directory.glob("step_d01*"))) as step, Dataset(next(directory.glob("wrfout_d01*"))) as hist:
        q = get(step, "QVAPOR")
        rate = get(step, "RQVFTEN")[1:]
        n = STEPS_PER_MINUTE
        assert len(q) == 2*n + 1 and len(hist.dimensions["Time"]) == 3
        assert np.isfinite(rate).all() and np.max(np.abs(rate)) > 0
        def windows(field):
            return field.reshape(2, n, *field.shape[1:]).sum(axis=1)
        acc = get(hist, "ARQ_TEND_ADV")[1:]
        np.testing.assert_allclose(acc, DT*windows(rate), atol=1e-10, rtol=1e-6)
        mu = get(step, "MU") + get(step, "MUB")
        mass = mu[:, None] * get(hist, "C1H")[0, :, None, None] + get(hist, "C2H")[0, :, None, None]
        if case in {"positive", "original"}:
            change = np.diff((mass*q)[::n], axis=0)
            predicted = DT * windows(rate * mass[1:])
            error = rms(change - predicted) / rms(change)
            print(f"{case}: local dry-mass-weighted vapor relative RMS residual {error:.3e}")
            assert error < 1e-4
        else:
            mass_correction = windows(q[:-1] * np.diff(mass, axis=0) / mass[1:])
            predicted = acc - mass_correction + get(hist, "AQVBLTEN")[1:] + get(hist, "AQVMPTEN")[1:]
            change = np.diff(q[::n], axis=0)
            errors = [rms(r)/rms(d) for r, d in zip(change-predicted, change)]
            print(f"{case}: local vapor relative RMS residual per minute {errors}")
            assert max(errors) < 0.02
        water = sum(get(hist, v) for v in ("QVAPOR", "QCLOUD", "QRAIN", "QICE", "QSNOW", "QGRAUP"))
        layers = -get(hist, "DNW")[0, :, None, None] / 9.81
        storage = (water * mass[::n] * layers).sum(axis=1).mean(axis=(1, 2))
        evaporation = DT * windows(get(step, "QFX")[1:]).mean(axis=(1, 2))
        rain = np.diff(get(hist, "RAINNC").mean(axis=(1, 2)))
        if case == "rain":
            assert rain.sum() > 0
        residual = np.diff(storage) - evaporation + rain
        print(f"{case}: domain water residual per minute (mm) {residual}")
        assert max(abs(residual)) < (1e-6 if case in {"positive", "original"} else 5e-5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    root = parser.parse_args().directory.resolve()
    root.mkdir(parents=True, exist_ok=False)
    for case_name in ("positive", "original", "physics", "rain"):
        setup(root / case_name, case_name)
        check(root / case_name, case_name)
