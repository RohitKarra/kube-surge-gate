import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as eks from "aws-cdk-lib/aws-eks";
import * as iam from "aws-cdk-lib/aws-iam";
import { Construct } from "constructs";

export interface EksNestedStackProps extends cdk.NestedStackProps {
  readonly vpc: ec2.IVpc;
  readonly clusterName?: string;
  readonly kubernetesVersion?: string;
}

/**
 * EKS nested stack: cluster, managed node group and IAM roles.
 * Uses the L1 CfnCluster / CfnNodegroup constructs so `cdk synth` works
 * offline without a kubectl Lambda layer or asset upload.
 */
export class EksNestedStack extends cdk.NestedStack {
  public readonly cluster: eks.CfnCluster;
  public readonly clusterRole: iam.Role;
  public readonly nodeRole: iam.Role;

  constructor(scope: Construct, id: string, props: EksNestedStackProps) {
    super(scope, id, props);
    const clusterName = props.clusterName ?? "surge-gate";
    const kubernetesVersion = props.kubernetesVersion ?? "1.32";

    this.clusterRole = new iam.Role(this, "ClusterRole", {
      assumedBy: new iam.ServicePrincipal("eks.amazonaws.com"),
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName("AmazonEKSClusterPolicy"),
      ],
    });
    this.nodeRole = new iam.Role(this, "NodeRole", {
      assumedBy: new iam.ServicePrincipal("ec2.amazonaws.com"),
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName(
          "AmazonEKSWorkerNodePolicy",
        ),
        iam.ManagedPolicy.fromAwsManagedPolicyName(
          "AmazonEC2ContainerRegistryReadOnly",
        ),
        iam.ManagedPolicy.fromAwsManagedPolicyName("AmazonEKS_CNI_Policy"),
      ],
    });

    this.cluster = new eks.CfnCluster(this, "Cluster", {
      name: clusterName,
      version: kubernetesVersion,
      roleArn: this.clusterRole.roleArn,
      resourcesVpcConfig: {
        subnetIds: props.vpc.privateSubnets.map((s) => s.subnetId),
        endpointPublicAccess: true,
        endpointPrivateAccess: true,
      },
      logging: {
        clusterLogging: {
          enabledTypes: [
            { type: "api" },
            { type: "audit" },
            { type: "authenticator" },
          ],
        },
      },
    });

    const nodeGroup = new eks.CfnNodegroup(this, "SurgeNodeGroup", {
      clusterName: this.cluster.name ?? clusterName,
      nodegroupName: `${clusterName}-surge-nodes`,
      nodeRole: this.nodeRole.roleArn,
      subnets: props.vpc.privateSubnets.map((s) => s.subnetId),
      instanceTypes: ["t3.large"],
      scalingConfig: { minSize: 2, desiredSize: 3, maxSize: 10 },
      amiType: "AL2023_x86_64_STANDARD",
      capacityType: "ON_DEMAND",
    });
    nodeGroup.addResourceDependency(this.cluster);

    new cdk.CfnOutput(this, "ClusterName", {
      value: this.cluster.name ?? clusterName,
    });
    new cdk.CfnOutput(this, "ClusterArn", {
      value: this.cluster.attrArn,
    });
    new cdk.CfnOutput(this, "ClusterEndpoint", {
      value: this.cluster.attrEndpoint,
    });
  }
}
