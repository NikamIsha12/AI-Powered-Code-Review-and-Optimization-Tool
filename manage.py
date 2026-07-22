#!/usr/bin/env python
import os
import sys

# ----------------------------------------------------------------------
# ML thread-safety guards. MUST be set before torch / transformers /
# tokenizers / faiss / numpy import, anywhere in the process.
#
# Background:
#   The review pipeline runs inside a threading.Thread worker
#   (apps/reviews/tasks.py). On arm64 macOS + Python 3.12, several ML
#   C-extensions initialize their own thread pools at import time and
#   crash with SIGSEGV when that initialization is triggered from a
#   non-main Python thread. Symptoms include the "leaked semaphore"
#   warning from Python's multiprocessing resource_tracker and exit
#   code 139.
#
# These env vars disable the parallelism that is known to crash:
#   TOKENIZERS_PARALLELISM=false  -> HuggingFace tokenizers (Rust) stop
#                                    spawning a worker pool
#   OMP_NUM_THREADS=1             -> torch's OpenMP runtime stays single-
#                                    threaded
#   MKL_NUM_THREADS / OPENBLAS_NUM_THREADS=1
#                                 -> BLAS backends used by numpy/scipy
#                                    do not fight torch for cores
#
# We use setdefault so an operator can override per-deploy via the shell
# environment (e.g. set OMP_NUM_THREADS=4 on a Linux server).
# ----------------------------------------------------------------------
os.environ.setdefault('TOKENIZERS_PARALLELISM', 'false')
os.environ.setdefault('OMP_NUM_THREADS', '1')
os.environ.setdefault('MKL_NUM_THREADS', '1')
os.environ.setdefault('OPENBLAS_NUM_THREADS', '1')


def main():
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
    try:
        from django.core.management import execute_from_command_line
    except ImportError as exc:
        raise ImportError(
            "Couldn't import Django. Is it installed and the virtualenv active?"
        ) from exc
    execute_from_command_line(sys.argv)


if __name__ == '__main__':
    main()
