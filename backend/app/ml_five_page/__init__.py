"""ML Five-Page Scan: a separate copy of the 5-page Privacy Policy Scan Agent, for ML work.

Built from the original by an import-rewriting copy; the original agent (app/scanner, app/scoring, ... ) is not changed by anything here.
It shares the configuration, the database tables, authentication and the job queue with the original; its jobs carry mlfive_* job types and its
API lives under /api/v1/ml-five-page and /api/v1/ml-five-page-agent."""
