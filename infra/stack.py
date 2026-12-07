from pathlib import Path

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack, TimeZone
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_scheduler_targets as targets
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subs
from constructs import Construct

from badminton_bot import polls
from badminton_bot.poll_close import TICK_MINUTES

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

        # Weekly attendance poll: post on one day, stop and tally on another. One pair of
        # schedules per template. Lambda does not retry function errors (retry_attempts=0).
        # Scheduler's own delivery retry (CDK default: 185 attempts / 24 h) only covers failed
        # invokes and is harmless here: a redelivered post is skipped by its weekly_polls row, a
        # redelivered close is a no-op.
        poll_post = function("PollPost", "poll_post", 60, memory=256)
        poll_close = function("PollClose", "poll_close", 60, memory=256)
        for fn in (poll_post, poll_close):
            fn.configure_async_invoke(retry_attempts=0)
        for t in polls.TEMPLATES.values():
            for name, fn, weekday, at in (
                ("PollPost", poll_post, t.post_weekday, t.post_time),
                ("PollClose", poll_close, t.close_weekday, t.close_time),
            ):
                scheduler.Schedule(
                    self,
                    f"{name}Schedule-{t.id}",
                    schedule=scheduler.ScheduleExpression.cron(
                        minute=str(at.minute),
                        hour=str(at.hour),
                        week_day=polls.CRON_DAYS[weekday],
                        time_zone=TimeZone.EUROPE_WARSAW,
                    ),
                    target=targets.LambdaInvoke(
                        fn, input=scheduler.ScheduleTargetInput.from_object({"poll": t.id})
                    ),
                )

        # Per-booking polls (offered after /book): close the due ones every TICK_MINUTES. A failed
        # run is retried by the next tick (a poll stays open until its organizer DM went out).
        booking_polls_close = function("BookingPollsClose", "booking_polls_close", 60, memory=256)
        booking_polls_close.configure_async_invoke(retry_attempts=0)
        scheduler.Schedule(
            self,
            "BookingPollsCloseSchedule",
            schedule=scheduler.ScheduleExpression.rate(Duration.minutes(TICK_MINUTES)),
            target=targets.LambdaInvoke(booking_polls_close),
        )

        # Up to 4 models x 60 s LLM timeout, plus Telegram calls.
        worker = function("Worker", "worker", 300)
        # Not retried: replies and bookings are side effects; the user can resend.
        worker.configure_async_invoke(retry_attempts=0)
        # freellmpool keeps quota/stats under ~/.config; /tmp is Lambda's only writable path.
        worker.add_environment("HOME", "/tmp")

        # TwojTenis tokens (at most 24 h), pending logins and confirmations; all expire by TTL.
        table = dynamodb.Table(
            self,
            "BotState",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            time_to_live_attribute="expires_at",
            billing_mode=dynamodb.BillingMode.PROVISIONED,  # 5/5 is inside the free tier
            read_capacity=5,
            write_capacity=5,
            removal_policy=RemovalPolicy.DESTROY,
        )
        table.grant_read_write_data(worker)
        worker.add_environment("TABLE_NAME", table.table_name)

        webhook = function("Webhook", "webhook", 10, memory=256)
        webhook.add_environment("WORKER_FUNCTION", worker.function_name)
        worker.grant_invoke(webhook)
        # Public by design: Telegram can't sign requests; the handler checks the secret token.
        url = webhook.add_function_url(auth_type=lambda_.FunctionUrlAuthType.NONE)
        CfnOutput(self, "WebhookUrl", value=url.url)

        # Source files of ingested documents. No grants: only the maintainer's profile writes it.
        bucket = s3.Bucket(
            self,
            "KnowledgeOriginals",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.RETAIN,
        )
        CfnOutput(self, "KnowledgeBucket", value=bucket.bucket_name)

        topic = sns.Topic(self, "Alarms")
        topic.add_subscription(subs.EmailSubscription(alarm_email))
        for fn in (worker, webhook, poll_post, poll_close, booking_polls_close):
            fn.metric_errors(period=Duration.hours(1)).create_alarm(
                self,
                f"{fn.node.id}Failing",
                threshold=1,
                evaluation_periods=1,
                comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            ).add_alarm_action(cw_actions.SnsAction(topic))
        # Three failed runs in an hour = the schedule cache is going stale.
        refresh.metric_errors(period=Duration.hours(1)).create_alarm(
            self,
            "RefreshFailing",
            threshold=3,
            evaluation_periods=1,
            comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
        ).add_alarm_action(cw_actions.SnsAction(topic))
