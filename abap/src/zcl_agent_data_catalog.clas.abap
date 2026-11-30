"! The allow-list of the agent data service (ZAGENT_DATA_OBJ, ZAGENT_DATA_FLD)
"! and the mapping between object names and OData names.
CLASS zcl_agent_data_catalog DEFINITION
  PUBLIC
  FINAL
  CREATE PUBLIC.

  PUBLIC SECTION.
    TYPES ty_object  TYPE zagent_data_obj.
    TYPES tt_objects TYPE STANDARD TABLE OF ty_object WITH DEFAULT KEY.
    TYPES ty_field_rule  TYPE zagent_data_fld.
    TYPES tt_field_rules TYPE STANDARD TABLE OF ty_field_rule WITH DEFAULT KEY.

    CONSTANTS c_default_max_rows TYPE i VALUE 1000.
    CONSTANTS c_set_suffix TYPE string VALUE `Set`.

    "! All enabled objects, ordered by name.
    METHODS enabled_objects
      RETURNING VALUE(rt_objects) TYPE tt_objects.

    "! One enabled object by its name.
    METHODS object_by_name
      IMPORTING iv_object_name   TYPE csequence
      RETURNING VALUE(rs_object) TYPE ty_object
      RAISING   zcx_agent_data.

    "! The enabled TABL/VIEW/DDLS object behind an OData entity set name.
    METHODS object_by_entity_set
      IMPORTING iv_entity_set    TYPE csequence
      RETURNING VALUE(rs_object) TYPE ty_object
      RAISING   zcx_agent_data.

    "! The enabled FUNC object behind an OData function import name.
    METHODS object_by_function_import
      IMPORTING iv_function_import TYPE csequence
      RETURNING VALUE(rs_object)   TYPE ty_object
      RAISING   zcx_agent_data.

    "! Field rules of one object (empty = every field is exposed).
    METHODS field_rules
      IMPORTING iv_object_name  TYPE csequence
      RETURNING VALUE(rt_rules) TYPE tt_field_rules.

    "! Latest change of the allow-list (objects and fields).
    METHODS last_change
      RETURNING VALUE(rv_timestamp) TYPE timestampl.

    "! OData entity type / function import name of an object name.
    CLASS-METHODS odata_name
      IMPORTING iv_object_name TYPE csequence
      RETURNING VALUE(rv_name) TYPE string.

    "! OData entity set name of an object name.
    CLASS-METHODS entity_set_name
      IMPORTING iv_object_name TYPE csequence
      RETURNING VALUE(rv_name) TYPE string.

    "! Row cap of an object (MAX_ROWS, default 1000).
    CLASS-METHODS max_rows
      IMPORTING is_object      TYPE ty_object
      RETURNING VALUE(rv_rows) TYPE i.

ENDCLASS.


CLASS zcl_agent_data_catalog IMPLEMENTATION.

  METHOD enabled_objects.
    SELECT * FROM zagent_data_obj
      WHERE enabled = @abap_true
      ORDER BY object_name
      INTO TABLE @rt_objects.
  ENDMETHOD.

  METHOD object_by_name.
    DATA lv_name TYPE zagent_data_obj-object_name.
    lv_name = to_upper( iv_object_name ).
    SELECT SINGLE * FROM zagent_data_obj
      WHERE object_name = @lv_name
        AND enabled     = @abap_true
      INTO @rs_object.
    IF sy-subrc <> 0.
      RAISE EXCEPTION TYPE zcx_agent_data
        EXPORTING textid = zcx_agent_data=>not_enabled
                  iv_v1  = lv_name.
    ENDIF.
  ENDMETHOD.

  METHOD object_by_entity_set.
    LOOP AT enabled_objects( ) INTO DATA(ls_object) WHERE object_type <> 'FUNC'.
      IF entity_set_name( ls_object-object_name ) = iv_entity_set.
        rs_object = ls_object.
        RETURN.
      ENDIF.
    ENDLOOP.
    RAISE EXCEPTION TYPE zcx_agent_data
      EXPORTING textid = zcx_agent_data=>unknown_entity_set
                iv_v1  = iv_entity_set.
  ENDMETHOD.

  METHOD object_by_function_import.
    LOOP AT enabled_objects( ) INTO DATA(ls_object) WHERE object_type = 'FUNC'.
      IF odata_name( ls_object-object_name ) = iv_function_import.
        rs_object = ls_object.
        RETURN.
      ENDIF.
    ENDLOOP.
    RAISE EXCEPTION TYPE zcx_agent_data
      EXPORTING textid = zcx_agent_data=>unknown_entity_set
                iv_v1  = iv_function_import.
  ENDMETHOD.

  METHOD field_rules.
    DATA lv_name TYPE zagent_data_fld-object_name.
    lv_name = to_upper( iv_object_name ).
    SELECT * FROM zagent_data_fld
      WHERE object_name = @lv_name
      ORDER BY fieldname
      INTO TABLE @rt_rules.
  ENDMETHOD.

  METHOD last_change.
    SELECT MAX( changed_at ) FROM zagent_data_obj INTO @DATA(lv_objects).
    SELECT MAX( changed_at ) FROM zagent_data_fld INTO @DATA(lv_fields).
    rv_timestamp = nmax( val1 = lv_objects val2 = lv_fields ).
  ENDMETHOD.

  METHOD odata_name.
    rv_name = translate( val = to_upper( condense( iv_object_name ) ) from = `/` to = `_` ).
    IF rv_name IS NOT INITIAL AND rv_name(1) = `_`.
      rv_name = |NS{ rv_name }|.
    ENDIF.
  ENDMETHOD.

  METHOD entity_set_name.
    rv_name = odata_name( iv_object_name ) && c_set_suffix.
  ENDMETHOD.

  METHOD max_rows.
    rv_rows = COND #( WHEN is_object-max_rows > 0 THEN is_object-max_rows ELSE c_default_max_rows ).
  ENDMETHOD.

ENDCLASS.
