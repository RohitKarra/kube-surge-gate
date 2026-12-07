#!/usr/bin/env node
/**
 * kube-surge-gate landing-zone CDK app (TypeScript).
 *
 * Synthesises the same landing zone as cdk-python/: a standardised EKS
 * landing zone with pre-configured observability. The two implementations
 * are kept in parity on purpose — the blueprint calls for CDK in both
 * languages — and both synthesise the same logical architecture.
 *
 *   npm install
 *   npx cdk synth        # or: npm run synth
 */
import * as cdk from "aws-cdk-lib";
import { LandingZoneStack } from "../lib/landing-zone-stack";

const app = new cdk.App({
  outdir: `${__dirname}/../cdk.out`,
});

new LandingZoneStack(app, "KubeSurgeGateLandingZone", {
  env: {
    account: process.env.CDK_DEFAULT_ACCOUNT ?? "123456789012",
    region: process.env.CDK_DEFAULT_REGION ?? "us-east-1",
  },
  description: "kube-surge-gate landing zone: VPC + EKS + observability",
});

app.synth();
