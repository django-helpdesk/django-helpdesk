#!/usr/bin/env python
"""
Usage:
$ uv sync
$ source .venv/bin/activate

# To run entire test suite
$ python quicktest.py

# Run specific tests
$ python quicktest.py -v 2 tests.<your_test_1> tests.<your_test_2>
"""

import argparse
import os
import sys
from pathlib import Path

import django
from django.test.runner import DiscoverRunner

if __name__ == "__main__":
    """
    Parse which tests the user wants to run with what verbosity
    and run them via a custom test runner.
    """
    parser = argparse.ArgumentParser(usage="[args]", description="Run Django tests.")
    parser.add_argument("tests", nargs="*", type=str, default=["."])
    parser.add_argument("--verbosity", "-v", nargs="?", type=int, default=1)
    args = parser.parse_args()
    # Make the base the e2e folder if trying to run e2e tests
    e2e_test_base = "tests/e2e"
    top_level = (
        str(Path(e2e_test_base))
        if any(e2e_test_base in Path(test_path).as_posix() for test_path in args.tests)
        else None
    )
    if top_level and len(args.tests) > 1:
        print(
            "Using the E2E test path to run all E2E tests only supports a single argument."
        )
        sys.exit(True)
    print(f"Running tests using Django version {django.get_version()}...")
    os.environ["DJANGO_SETTINGS_MODULE"] = "tests.test_settings"
    django.setup()
    test_runner = DiscoverRunner(
        verbosity=args.verbosity, top_level=str(Path(top_level))
    )
    failures = test_runner.run_tests(args.tests)
    sys.exit(bool(failures))
