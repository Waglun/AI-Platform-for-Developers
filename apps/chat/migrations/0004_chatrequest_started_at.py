from django.db import migrations, models
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [("chat", "0003_chatrequest")]
    operations = [migrations.AddField(
        model_name="chatrequest", name="started_at",
        field=models.DateTimeField(default=django.utils.timezone.now),
    )]
