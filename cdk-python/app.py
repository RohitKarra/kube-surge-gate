#!/usr/bin/env python3
"""kube-surge-gate landing-zone CDK app (Python).

Synthesises a standardised EKS landing zone with pre-configured
observability for the surge-gate workload. No real AWS account is needed
to synthesise: the target account/region come from the CDK_DEFAULT_ACCOUNT
/ CDK_DEFAULT_REGION environment variables and default to the well-known
example placeholders.

    cd cdk-python
    python -m venv .venv && source .venv/bin/activate
    pip install -r requirements.txt
    cdk synth            # or: python app.py
"""

import os

import aws_cdk as cdk

from ksg_cdk.landing_zone_stack import LandingZoneStack

# Explicit outdir: the jsii child process does not reliably inherit the
# shell cwd, so the default relative "cdk.out" can end up nowhere.
app = cdk.App(outdir=os.path.join(os.path.dirname(os.path.abspath(__file__)), "cdk.out"))

LandingZoneStack(
    app,
    "KubeSurgeGateLandingZone",
    env=cdk.Environment(
        account=os.environ.get("CDK_DEFAULT_ACCOUNT", "123456789012"),
        region=os.environ.get("CDK_DEFAULT_REGION", "us-east-1"),
    ),
    description="kube-surge-gate landing zone: VPC + EKS + observability",
)

app.synth()
