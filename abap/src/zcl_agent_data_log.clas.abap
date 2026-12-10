"! Writes one ZAGENT_DATA_LOG row per call of the agent data service.
CLASS zcl_agent_data_log DEFINITION
  PUBLIC
  FINAL
  CREATE PUBLIC.

  PUBLIC SECTION.
    CONSTANTS:
      BEGIN OF c_operation,
        query  TYPE zagent_data_log-operation VALUE 'QUERY',
        get    TYPE zagent_data_log-operation VALUE 'GET',
        call   TYPE zagent_data_log-operation VALUE 'CALL',
        denied TYPE zagent_data_log-operation VALUE 'DENIED',
        error  TYPE zagent_data_log-operation VALUE 'ERROR',
        skip   TYPE zagent_data_log-operation VALUE 'MODELSKIP',
      END OF c_operation.

    "! @parameter iv_filter_text | filter or reason, cut at 255 characters
    "! @parameter rv_log_id | key of the written row
    METHODS write
      IMPORTING iv_object_name   TYPE csequence
                iv_operation     TYPE zagent_data_log-operation
                iv_filter_text   TYPE csequence OPTIONAL
                iv_row_count     TYPE i OPTIONAL
                iv_duration_ms   TYPE i OPTIONAL
      RETURNING VALUE(rv_log_id) TYPE sysuuid_x16.

ENDCLASS.


CLASS zcl_agent_data_log IMPLEMENTATION.

  METHOD write.
    DATA ls_log TYPE zagent_data_log.
    TRY.
        rv_log_id = cl_system_uuid=>create_uuid_x16_static( ).
      CATCH cx_uuid_error.
        RETURN.
    ENDTRY.
    ls_log-log_id      = rv_log_id.
    ls_log-username    = sy-uname.
    ls_log-object_name = to_upper( iv_object_name ).
    ls_log-operation   = iv_operation.
    ls_log-filter_text = iv_filter_text.
    ls_log-row_count   = iv_row_count.
    ls_log-duration_ms = iv_duration_ms.
    GET TIME STAMP FIELD ls_log-logged_at.
    INSERT zagent_data_log FROM @ls_log.
  ENDMETHOD.

ENDCLASS.
