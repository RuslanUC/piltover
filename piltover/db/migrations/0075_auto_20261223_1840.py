from tortoise import fields
from tortoise import migrations
from tortoise.migrations import operations as ops


class Migration(migrations.Migration):
    dependencies = [('models', '0074_auto_20261216_1854')]

    initial = False

    operations = [
        ops.AddField(
            model_name='Channel',
            name='is_public',
            field=fields.BooleanField(default=False),
        ),
    ]
