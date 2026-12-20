"""Use the actual CI Chrome container plus the production archive helper."""
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github" / "scripts"))
import session_browser_cache as cache
import session_chrome as chrome


identity, _, source, _ = chrome.locations()
assert source.joinpath("Local State").is_file(), "Native Chrome Profile absent"
info = chrome.owned_container()
assert info and info["State"]["Running"], "Chrome Session does not own its expected mounts"
assert chrome.browser(info, "version") == ".".join(map(str, cache.chrome_version()))
chrome.hold(time.time(), 300)
assert chrome.profile_closed(source)
archive = identity / "synthetic-profile.enc"
target = identity / "ubuntu-copy"
fixture_key = "69" * 32  # CI-only test data, no runtime credential.
scope = cache.fixed_chrome_scope()
cache.save_closed_profile(source, archive, scope, "1460-1", fixture_key)
assert cache.restore_profile(archive, target, scope, cache.validate_browser_version, fixture_key) == "restored"
assert target.joinpath("Local State").is_file()
assert not os.path.lexists(target / "SingletonLock")
print("Official image with the Runner Chrome version closed normally; synthetic archive restored")
