"""Network nested stack: VPC, subnets, NAT and flow logs.

The landing zone uses a deliberately small footprint so a demo / dev
account can run it cheaply: two AZs, one NAT gateway, private subnets
for EKS worker nodes and public subnets for the load balancer.
"""

import aws_cdk as cdk
import aws_cdk.aws_ec2 as ec2
from constructs import Construct


class NetworkNestedStack(cdk.NestedStack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # Pin AZs explicitly from the stack region: without this, CDK
        # performs an AWS API lookup for availability zones at synth time,
        # which requires configured credentials. Pinned AZs keep
        # `cdk synth` fully offline and deterministic.
        region = cdk.Stack.of(self).region
        self.vpc = ec2.Vpc(
            self,
            "SurgeVpc",
            ip_addresses=ec2.IpAddresses.cidr("10.42.0.0/16"),
            availability_zones=[f"{region}a", f"{region}b"],
            nat_gateways=1,
            subnet_configuration=[
                ec2.SubnetConfiguration(
                    name="public",
                    subnet_type=ec2.SubnetType.PUBLIC,
                    cidr_mask=24,
                ),
                ec2.SubnetConfiguration(
                    name="private",
                    subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS,
                    cidr_mask=24,
                ),
            ],
            flow_logs={
                "SurgeFlowLog": ec2.FlowLogOptions(
                    destination=ec2.FlowLogDestination.to_cloud_watch_logs(),
                    traffic_type=ec2.FlowLogTrafficType.ALL,
                )
            },
        )

        cdk.CfnOutput(
            self,
            "VpcId",
            value=self.vpc.vpc_id,
            description="Landing-zone VPC id",
        )
        cdk.CfnOutput(
            self,
            "PrivateSubnetIds",
            value=cdk.Fn.join(",", [s.subnet_id for s in self.vpc.private_subnets]),
            description="Private subnet ids (EKS worker nodes)",
        )
