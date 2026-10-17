import aws_cdk as cdk

from infra.stack import BotStack

app = cdk.App()
BotStack(
    app,
    "BadmintonBot",
    alarm_email=app.node.get_context("alarm_email"),
    env=cdk.Environment(region="eu-central-1"),
)
app.synth()
