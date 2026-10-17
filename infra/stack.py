from pathlib import Path

from aws_cdk import Duration, Stack, TimeZone
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_scheduler_targets as targets
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subs
from constructs import Construct

SSM_PREFIX = "/badminton-bot"
# Absolute: the CDK (jsii) process resolves relative paths from its own working directory.
LAMBDA_BUILD = Path(__file__).resolve().parent.parent / "build" / "lambda"


class BotStack(Stack):
    def __init__(self, scope: Construct, id: str, *, alarm_email: str, **kwargs) -> None:
        super().__init__(scope, id, **kwargs)

        code = lambda_.Code.from_asset(str(LAMBDA_BUILD))
        env = {"SSM_PREFIX": SSM_PREFIX}
        ssm_read = iam.PolicyStatement(
            actions=["ssm:GetParameters"],
            resources=[
                self.format_arn(
                    service="ssm", resource="parameter", resource_name=SSM_PREFIX.strip("/") + "/*"
                )
            ],
        )

        def function(name: str, handler: str, timeout_s: int, memory: int = 512):
            fn = lambda_.Function(
                self,
                name,
                runtime=lambda_.Runtime.PYTHON_3_13,
                code=code,
                handler=f"badminton_bot.handlers.{handler}",
                timeout=Duration.seconds(timeout_s),
                memory_size=memory,
                environment=env,
                logging_format=lambda_.LoggingFormat.JSON,
                application_log_level_v2=lambda_.ApplicationLogLevel.INFO,
            )
            fn.add_to_role_policy(ssm_read)
            return fn

        refresh = function("Refresh", "refresh", 300)
        # A failed run is not retried: the next one is 30 minutes away.
        refresh.configure_async_invoke(retry_attempts=0)

        scheduler.Schedule(
            self,
            "RefreshSchedule",
            schedule=scheduler.ScheduleExpression.cron(
                minute="0/30", hour="7-22", time_zone=TimeZone.EUROPE_WARSAW
            ),
            target=targets.LambdaInvoke(refresh),
        )

        topic = sns.Topic(self, "Alarms")
        topic.add_subscription(subs.EmailSubscription(alarm_email))
        # Three failed runs in an hour = the schedule cache is going stale.
        refresh.metric_errors(period=Duration.hours(1)).create_alarm(
            self,
            "RefreshFailing",
            threshold=3,
            evaluation_periods=1,
            comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
        ).add_alarm_action(cw_actions.SnsAction(topic))
