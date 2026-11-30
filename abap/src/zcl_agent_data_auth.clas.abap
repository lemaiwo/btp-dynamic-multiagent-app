"! Authority checks of the agent data service.
"! <ul>
"! <li>TABL and VIEW: S_TABU_NAM with ACTVT 03 on the object name.</li>
"! <li>DDLS: CDS access control applies to the SELECT itself; when no DCL
"! protects the entity (no row in ACMDCLMETADATAEN), S_TABU_NAM ACTVT 03
"! on the entity name is checked as well.</li>
"! <li>FUNC: S_RFC with RFC_TYPE FUNC, RFC_NAME = module, ACTVT 16 (the own
"! authorization object ZAGENT_FM could not be created through ADT).</li>
"! </ul>
CLASS zcl_agent_data_auth DEFINITION
  PUBLIC
  FINAL
  CREATE PUBLIC.

  PUBLIC SECTION.
    INTERFACES zif_agent_data_auth.

  PRIVATE SECTION.
    METHODS has_access_control
      IMPORTING iv_entity        TYPE csequence
      RETURNING VALUE(rv_result) TYPE abap_bool.

    METHODS check_tabu_nam
      IMPORTING iv_name           TYPE csequence
      RETURNING VALUE(rv_allowed) TYPE abap_bool.

ENDCLASS.


CLASS zcl_agent_data_auth IMPLEMENTATION.

  METHOD zif_agent_data_auth~may_read.
    IF iv_object_type = 'DDLS' AND has_access_control( iv_object_name ) = abap_true.
      rv_allowed = abap_true.
      RETURN.
    ENDIF.
    rv_allowed = check_tabu_nam( iv_object_name ).
  ENDMETHOD.

  METHOD zif_agent_data_auth~may_call.
    DATA lv_name TYPE rs38l_fnam.
    lv_name = iv_function_name.
    AUTHORITY-CHECK OBJECT 'S_RFC'
      ID 'RFC_TYPE' FIELD 'FUNC'
      ID 'RFC_NAME' FIELD lv_name
      ID 'ACTVT'    FIELD '16'.
    rv_allowed = xsdbool( sy-subrc = 0 ).
  ENDMETHOD.

  METHOD check_tabu_nam.
    DATA lv_table TYPE tabname.
    lv_table = iv_name.
    AUTHORITY-CHECK OBJECT 'S_TABU_NAM'
      ID 'ACTVT' FIELD '03'
      ID 'TABLE' FIELD lv_table.
    rv_allowed = xsdbool( sy-subrc = 0 ).
  ENDMETHOD.

  METHOD has_access_control.
    DATA lv_entity TYPE c LENGTH 30.
    lv_entity = to_upper( iv_entity ).
    SELECT SINGLE @abap_true FROM acmdclmetadataen
      WHERE entity_id = @lv_entity
      INTO @rv_result.
  ENDMETHOD.

ENDCLASS.
