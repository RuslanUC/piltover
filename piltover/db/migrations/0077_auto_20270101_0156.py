from tortoise import fields
from tortoise import migrations
from tortoise.migrations import operations as ops


class Migration(migrations.Migration):
    dependencies = [('models', '0076_auto_20261224_1649')]

    initial = False

    operations = [
        ops.AddField(
            model_name='Username',
            name='username_display',
            field=fields.CharField(max_length=64, null=True),
        ),
        ops.RunSQL('UPDATE username SET username_display = username'),
        ops.AlterField(
            model_name='Username',
            name='username_display',
            field=fields.CharField(max_length=64),
        ),
    ]
