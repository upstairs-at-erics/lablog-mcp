from django.core.management import call_command

from changelog.models import Brief, ChangeEntry, Guest, Host, Service


def test_seed_demo_creates_sample_inventory(db, capsys):
    call_command("seed_demo")
    assert set(Host.objects.values_list("slug", flat=True)) == {"node-1", "node-2", "nas-1"}
    assert set(Guest.objects.values_list("slug", flat=True)) == {"docker-1", "db-1"}
    assert set(Service.objects.values_list("slug", flat=True)) == {"traefik", "postgres", "lablog"}
    assert Brief.objects.filter(external_ref__startswith="demo:").count() == 3
    assert ChangeEntry.objects.filter(external_ref__startswith="demo:").count() == 4
    first = capsys.readouterr().out

    call_command("seed_demo")
    assert Brief.objects.filter(external_ref__startswith="demo:").count() == 3
    assert ChangeEntry.objects.filter(external_ref__startswith="demo:").count() == 4
    assert "0 brief(s)" in capsys.readouterr().out
    assert "Demo data:" in first
