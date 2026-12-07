"""EKS nested stack: cluster, managed node group and IAM roles.

Uses the L1 ``CfnCluster`` / ``CfnNodegroup`` constructs deliberately:
they synthesise without a kubectl Lambda layer or any asset upload, so
``cdk synth`` works offline. The same resources can be promoted to the
L2 ``aws_eks.Cluster`` construct when kubectl access is available.

The cluster is the landing zone for the surge-gate workload
(k8s/ manifests): the managed node group runs the surge-service pods,
and the cluster security group allows the ALB / control-plane traffic
the service needs.
"""

import aws_cdk as cdk
import aws_cdk.aws_ec2 as ec2
import aws_cdk.aws_eks as eks
import aws_cdk.aws_iam as iam
from constructs import Construct


class EksNestedStack(cdk.NestedStack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        vpc: ec2.IVpc,
        cluster_name: str = "surge-gate",
        kubernetes_version: str = "1.32",
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        self.cluster_role = iam.Role(
            self,
            "ClusterRole",
            assumed_by=iam.ServicePrincipal("eks.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "AmazonEKSClusterPolicy"
                )
            ],
        )
        self.node_role = iam.Role(
            self,
            "NodeRole",
            assumed_by=iam.ServicePrincipal("ec2.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "AmazonEKSWorkerNodePolicy"
                ),
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "AmazonEC2ContainerRegistryReadOnly"
                ),
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "AmazonEKS_CNI_Policy"
                ),
            ],
        )

        self.cluster = eks.CfnCluster(
            self,
            "Cluster",
            name=cluster_name,
            version=kubernetes_version,
            role_arn=self.cluster_role.role_arn,
            resources_vpc_config=eks.CfnCluster.ResourcesVpcConfigProperty(
                subnet_ids=[s.subnet_id for s in vpc.private_subnets],
                endpoint_public_access=True,
                endpoint_private_access=True,
            ),
            logging=eks.CfnCluster.LoggingProperty(
                cluster_logging=eks.CfnCluster.ClusterLoggingProperty(
                    enabled_types=[
                        eks.CfnCluster.LoggingTypeConfigProperty(type="api"),
                        eks.CfnCluster.LoggingTypeConfigProperty(type="audit"),
                        eks.CfnCluster.LoggingTypeConfigProperty(type="authenticator"),
                    ]
                )
            ),
        )

        self.node_group = eks.CfnNodegroup(
            self,
            "SurgeNodeGroup",
            cluster_name=self.cluster.name or cluster_name,
            nodegroup_name=f"{cluster_name}-surge-nodes",
            node_role=self.node_role.role_arn,
            subnets=[s.subnet_id for s in vpc.private_subnets],
            instance_types=["t3.large"],
            scaling_config=eks.CfnNodegroup.ScalingConfigProperty(
                min_size=2,
                desired_size=3,
                max_size=10,
            ),
            ami_type="AL2023_x86_64_STANDARD",
            capacity_type="ON_DEMAND",
        )
        self.node_group.add_resource_dependency(self.cluster)

        cdk.CfnOutput(self, "ClusterName", value=self.cluster.name or cluster_name)
        cdk.CfnOutput(self, "ClusterArn", value=self.cluster.attr_arn)
        cdk.CfnOutput(
            self,
            "ClusterEndpoint",
            value=self.cluster.attr_endpoint,
        )
