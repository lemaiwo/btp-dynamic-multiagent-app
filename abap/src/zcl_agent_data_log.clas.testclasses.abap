CLASS ltc_log DEFINITION FINAL FOR TESTING
  DURATION SHORT RISK LEVEL HARMLESS.

  PRIVATE SECTION.
    CLASS-DATA go_env TYPE REF TO if_osql_test_environment.
    CLASS-METHODS class_setup.
    CLASS-METHODS class_teardown.
    METHODS setup.
    METHODS writes_one_row FOR TESTING.
    METHODS long_filter_is_cut FOR TESTING.
ENDCLASS.


CLASS ltc_log IMPLEMENTATION.

  METHOD class_setup.
    go_env = cl_osql_test_environment=>create( i_dependency_list = VALUE #( ( 'ZAGENT_DATA_LOG' ) ) ).
  ENDMETHOD.

  METHOD class_teardown.
    go_env->destroy( ).
  ENDMETHOD.

  METHOD setup.
    go_env->clear_doubles( ).
  ENDMETHOD.

  METHOD writes_one_row.
    DATA(lv_id) = NEW zcl_agent_data_log( )->write(
      iv_object_name = 'scarr'
      iv_operation   = zcl_agent_data_log=>c_operation-query
      iv_filter_text = `CARRID = 'LH'`
      iv_row_count   = 3
      iv_duration_ms = 12 ).
    SELECT * FROM zagent_data_log INTO TABLE @DATA(lt_log).
    cl_abap_unit_assert=>assert_equals( act = lines( lt_log ) exp = 1 ).
    DATA(ls_log) = lt_log[ 1 ].
    cl_abap_unit_assert=>assert_equals( act = ls_log-log_id exp = lv_id ).
    cl_abap_unit_assert=>assert_equals( act = ls_log-object_name exp = 'SCARR' ).
    cl_abap_unit_assert=>assert_equals( act = ls_log-operation exp = 'QUERY' ).
    cl_abap_unit_assert=>assert_equals( act = ls_log-row_count exp = 3 ).
    cl_abap_unit_assert=>assert_equals( act = ls_log-username exp = sy-uname ).
    cl_abap_unit_assert=>assert_not_initial( ls_log-logged_at ).
  ENDMETHOD.

  METHOD long_filter_is_cut.
    NEW zcl_agent_data_log( )->write(
      iv_object_name = 'SCARR'
      iv_operation   = zcl_agent_data_log=>c_operation-query
      iv_filter_text = repeat( val = `x` occ = 400 ) ).
    SELECT SINGLE filter_text FROM zagent_data_log INTO @DATA(lv_filter).
    cl_abap_unit_assert=>assert_equals( act = strlen( lv_filter ) exp = 255 ).
  ENDMETHOD.

ENDCLASS.
