from . import leiaute_cons_sit_nfe_v4_00
from . import dfe_tipos_basicos_v1_00
from . import leiaute_nfe_v4_00

# spec_driven_model's SpecMixin._spec_prefix() walks each ancestor class's
# module, imports that module's PACKAGE, and looks for `spec_schema` /
# `spec_version` there to build the "nfe40" prefix used to look up
# `_nfe40_odoo_module` etc. Neither was ever declared here, so
# _spec_prefix() always returned (None, None) and every nfe.40.* leaf
# model (det, icms00, tdevtrib, ...) never got its dynamic table built --
# breaks NFe XML import (build_from_binding), though document emission
# is unaffected (different code path, doesn't use these leaf models).
spec_schema = "nfe"
spec_version = "4.0"
