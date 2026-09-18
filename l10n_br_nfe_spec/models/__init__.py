from . import spec_mixin
from . import v4_0

# See addons/l10n_br_nfe_spec/models/v4_0/__init__.py for the full
# explanation. The real fix needed BOTH packages: _register_hook() runs
# on `spec.mixin.nfe` itself (defined directly in this package, one
# level above v4_0/), so `_spec_prefix()`'s package walk needs
# spec_schema/spec_version declared HERE too -- the v4_0/ declaration
# alone only covers models defined inside v4_0/ (e.g. TdevTrib), not the
# mixin class that actually owns and triggers the build hook.
spec_schema = "nfe"
spec_version = "4.0"
