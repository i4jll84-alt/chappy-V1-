"""Cash-first account only. All operational inputs use the shared prospective cutoffs."""

from functools import partial

from ..plan_e_v2 import forward as base
from ..plan_e_v3.forward import main, run_scheduled
from . import CONFIG_FILE, execution, inputs, store

event = base.event
watch_codes = partial(base.watch_codes, journal=store)
run = partial(base.run, journal=store, input_reader=inputs, executor=execution)


def present(project):
    return (project / "config" / CONFIG_FILE).is_file()


def scheduled(project, *, now=None):
    return run_scheduled(project, now, present, run, store)


if __name__ == "__main__":
    main(run, scheduled)
