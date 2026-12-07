import * as cdk from "aws-cdk-lib";
import { Construct } from "constructs";
import { EksNestedStack } from "./eks-stack";
import { NetworkNestedStack } from "./network-stack";
import { ObservabilityNestedStack } from "./observability-stack";

export interface LandingZoneStackProps extends cdk.StackProps {
  readonly clusterName?: string;
}

/**
 * Landing-zone parent stack: wires the nested stacks together.
 *
 *   LandingZoneStack
 *   ├── NetworkNestedStack        VPC, subnets, NAT, flow logs
 *   ├── EksNestedStack            EKS cluster + managed node group
 *   └── ObservabilityNestedStack  CloudWatch dashboard, alarms, SNS
 */
export class LandingZoneStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: LandingZoneStackProps) {
    super(scope, id, props);
    const clusterName = props?.clusterName ?? "surge-gate";

    const network = new NetworkNestedStack(this, "Network");
    const eks = new EksNestedStack(this, "Eks", {
      vpc: network.vpc,
      clusterName,
    });
    new ObservabilityNestedStack(this, "Observability", {
      clusterName,
    });

    new cdk.CfnOutput(this, "VpcId", { value: network.vpc.vpcId });
    new cdk.CfnOutput(this, "ClusterName", {
      value: eks.cluster.name ?? clusterName,
    });
  }
}
