"! Authority checks of the agent data service; injectable for tests.
INTERFACE zif_agent_data_auth PUBLIC.

  "! Read access to a table, DDIC view or CDS entity.
  "! @parameter iv_object_name | allow-listed object name
  "! @parameter iv_object_type | TABL, VIEW or DDLS
  "! @parameter rv_allowed | abap_true when the user may read
  METHODS may_read
    IMPORTING iv_object_name    TYPE csequence
              iv_object_type    TYPE zagent_object_type
    RETURNING VALUE(rv_allowed) TYPE abap_bool.

  "! Execution of an allow-listed function module.
  METHODS may_call
    IMPORTING iv_function_name  TYPE csequence
    RETURNING VALUE(rv_allowed) TYPE abap_bool.

ENDINTERFACE.
