CLASS ltc_query DEFINITION FINAL FOR TESTING
  DURATION SHORT RISK LEVEL HARMLESS.

  PRIVATE SECTION.
    CLASS-DATA go_env TYPE REF TO if_osql_test_environment.
    DATA mo_cut TYPE REF TO zcl_agent_data_query.
    DATA ms_request TYPE zcl_agent_data_query=>ty_request.

    CLASS-METHODS class_setup.
    CLASS-METHODS class_teardown.
    METHODS setup RAISING cx_static_check.

    METHODS cap_top_zero_gives_max FOR TESTING.
    METHODS cap_top_above_max_gives_max FOR TESTING.
    METHODS cap_top_below_max_kept FOR TESTING.
    METHODS cap_default_is_1000 FOR TESTING.
    METHODS select_keeps_keys FOR TESTING RAISING cx_static_check.
    METHODS hidden_field_refused FOR TESTING.
    METHODS injection_name_refused FOR TESTING.
    METHODS order_default_primary_key FOR TESTING RAISING cx_static_check.
    METHODS order_hidden_field_refused FOR TESTING.
    METHODS where_filters_rows FOR TESTING RAISING cx_static_check.
    METHODS top_caps_and_count_is_total FOR TESTING RAISING cx_static_check.
    METHODS skip_moves_the_page FOR TESTING RAISING cx_static_check.
    METHODS bad_where_is_fixed_error FOR TESTING.
    METHODS key_read_quotes_value FOR TESTING RAISING cx_static_check.
    METHODS key_read_not_found FOR TESTING.
    METHODS key_read_missing_key FOR TESTING.
ENDCLASS.


CLASS ltc_query IMPLEMENTATION.

  METHOD class_setup.
    go_env = cl_osql_test_environment=>create( i_dependency_list = VALUE #( ( 'SCARR' ) ) ).
  ENDMETHOD.

  METHOD class_teardown.
    go_env->destroy( ).
  ENDMETHOD.

  METHOD setup.
    go_env->clear_doubles( ).
    DATA lt_scarr TYPE STANDARD TABLE OF scarr WITH EMPTY KEY.
    lt_scarr = VALUE #( ( carrid = 'AA' carrname = 'American' currcode = 'USD' )
                        ( carrid = 'LH' carrname = 'Lufthansa' currcode = 'EUR' )
                        ( carrid = 'SN' carrname = 'Brussels' currcode = 'EUR' ) ).
    go_env->insert_test_data( lt_scarr ).
    mo_cut = NEW #( ).
    ms_request = VALUE #(
      object_name = 'SCARR'
      object_type = 'TABL'
      max_rows    = 2
      fields      = VALUE #( ( fieldname = 'MANDT' is_key = abap_true is_client = abap_true )
                             ( fieldname = 'CARRID' is_key = abap_true )
                             ( fieldname = 'CARRNAME' )
                             ( fieldname = 'CURRCODE' ) ) ).
  ENDMETHOD.

  METHOD cap_top_zero_gives_max.
    cl_abap_unit_assert=>assert_equals(
      act = zcl_agent_data_query=>effective_top( iv_top = 0 iv_max_rows = 50 ) exp = 50 ).
  ENDMETHOD.

  METHOD cap_top_above_max_gives_max.
    cl_abap_unit_assert=>assert_equals(
      act = zcl_agent_data_query=>effective_top( iv_top = 999999 iv_max_rows = 50 ) exp = 50 ).
  ENDMETHOD.

  METHOD cap_top_below_max_kept.
    cl_abap_unit_assert=>assert_equals(
      act = zcl_agent_data_query=>effective_top( iv_top = 2 iv_max_rows = 50 ) exp = 2 ).
  ENDMETHOD.

  METHOD cap_default_is_1000.
    cl_abap_unit_assert=>assert_equals(
      act = zcl_agent_data_query=>effective_top( iv_top = 5000 iv_max_rows = 0 ) exp = 1000 ).
  ENDMETHOD.

  METHOD select_keeps_keys.
    ms_request-select = VALUE #( ( `carrname` ) ).
    cl_abap_unit_assert=>assert_equals(
      act = mo_cut->field_list( ms_request ) exp = `MANDT, CARRID, CARRNAME` ).
  ENDMETHOD.

  METHOD hidden_field_refused.
    ms_request-select = VALUE #( ( `URL` ) ).
    TRY.
        mo_cut->field_list( ms_request ).
        cl_abap_unit_assert=>fail( 'hidden field must be refused' ).
      CATCH zcx_agent_data INTO DATA(lx).
        cl_abap_unit_assert=>assert_equals( act = lx->if_t100_message~t100key-msgno exp = '004' ).
    ENDTRY.
  ENDMETHOD.

  METHOD injection_name_refused.
    APPEND VALUE #( fieldname = 'CARRID; DROP' ) TO ms_request-fields.
    ms_request-select = VALUE #( ( `CARRID; DROP` ) ).
    TRY.
        mo_cut->field_list( ms_request ).
        cl_abap_unit_assert=>fail( 'an invalid column name must be refused' ).
      CATCH zcx_agent_data INTO DATA(lx).
        cl_abap_unit_assert=>assert_equals( act = lx->if_t100_message~t100key-msgno exp = '005' ).
    ENDTRY.
  ENDMETHOD.

  METHOD order_default_primary_key.
    cl_abap_unit_assert=>assert_equals( act = mo_cut->order_clause( ms_request ) exp = `PRIMARY KEY` ).
    ms_request-orderby = VALUE #( ( fieldname = `carrname` descending = abap_true ) ).
    cl_abap_unit_assert=>assert_equals( act = mo_cut->order_clause( ms_request ) exp = `CARRNAME DESCENDING` ).
  ENDMETHOD.

  METHOD order_hidden_field_refused.
    ms_request-orderby = VALUE #( ( fieldname = `URL` ) ).
    TRY.
        mo_cut->order_clause( ms_request ).
        cl_abap_unit_assert=>fail( 'order by a hidden field must be refused' ).
      CATCH zcx_agent_data INTO DATA(lx).
        cl_abap_unit_assert=>assert_equals( act = lx->if_t100_message~t100key-msgno exp = '004' ).
    ENDTRY.
  ENDMETHOD.

  METHOD where_filters_rows.
    ms_request-where = `CURRCODE = 'USD'`.
    DATA(ls_result) = mo_cut->select( ms_request ).
    cl_abap_unit_assert=>assert_equals( act = ls_result-row_count exp = 1 ).
    FIELD-SYMBOLS <lt> TYPE STANDARD TABLE.
    ASSIGN ls_result-data->* TO <lt>.
    DATA lt_rows TYPE STANDARD TABLE OF scarr WITH EMPTY KEY.
    lt_rows = <lt>.
    cl_abap_unit_assert=>assert_equals( act = lt_rows[ 1 ]-carrid exp = 'AA' ).
  ENDMETHOD.

  METHOD top_caps_and_count_is_total.
    ms_request-top = 100.
    ms_request-with_count = abap_true.
    DATA(ls_result) = mo_cut->select( ms_request ).
    cl_abap_unit_assert=>assert_equals( act = ls_result-row_count exp = 2 ).
    cl_abap_unit_assert=>assert_equals( act = ls_result-count exp = 3 ).
  ENDMETHOD.

  METHOD skip_moves_the_page.
    ms_request-skip = 2.
    DATA(ls_result) = mo_cut->select( ms_request ).
    cl_abap_unit_assert=>assert_equals( act = ls_result-row_count exp = 1 ).
    FIELD-SYMBOLS <lt> TYPE STANDARD TABLE.
    ASSIGN ls_result-data->* TO <lt>.
    DATA lt_rows TYPE STANDARD TABLE OF scarr WITH EMPTY KEY.
    lt_rows = <lt>.
    cl_abap_unit_assert=>assert_equals( act = lt_rows[ 1 ]-carrid exp = 'SN' ).
  ENDMETHOD.

  METHOD bad_where_is_fixed_error.
    " Guard: only exposed columns, literals, numbers and operators pass.
    DATA(lt_refused) = VALUE string_table(
      ( `NO_SUCH_COLUMN = 'X'` )
      ( `URL = 'X'` )
      ( `CARRID IN ( SELECT CARRID FROM SFLIGHT )` )
      ( `CARRID = @SY-UNAME` )
      ( `MANDT = '100'` )
      ( `CARRID = 'LH` ) ).
    LOOP AT lt_refused INTO DATA(lv_where).
      ms_request-where = lv_where.
      TRY.
          mo_cut->checked_where( ms_request ).
          cl_abap_unit_assert=>fail( |must be refused: { lv_where }| ).
        CATCH zcx_agent_data INTO DATA(lx).
          cl_abap_unit_assert=>assert_true(
            act = xsdbool( lx->if_t100_message~t100key-msgno = '004' OR lx->if_t100_message~t100key-msgno = '005' )
            msg = lv_where ).
      ENDTRY.
    ENDLOOP.

    DATA(lt_accepted) = VALUE string_table(
      ( `CURRCODE = 'USD'` )
      ( `CARRNAME = 'SELECT * FROM X; '' DROP'` )
      ( `( CARRID = 'LH' OR CARRID = 'SN' ) AND NOT CURRCODE <> 'EUR'` )
      ( `CARRNAME LIKE '%a%' ESCAPE '#'` )
      ( `CARRID IN ('LH','SN')` )
      ( `CARRID BETWEEN 'A' AND 'Z'` )
      ( `` ) ).
    LOOP AT lt_accepted INTO lv_where.
      ms_request-where = lv_where.
      TRY.
          cl_abap_unit_assert=>assert_equals( act = mo_cut->checked_where( ms_request ) exp = lv_where ).
        CATCH zcx_agent_data.
          cl_abap_unit_assert=>fail( |must pass: { lv_where }| ).
      ENDTRY.
    ENDLOOP.

    " What the guard cannot judge still ends in a fixed error.
    ms_request-where = `CARRID = 1 2 3 = = 4`.
    TRY.
        mo_cut->select( ms_request ).
        cl_abap_unit_assert=>fail( 'a bad WHERE must be a fixed error' ).
      CATCH zcx_agent_data INTO lx.
        cl_abap_unit_assert=>assert_equals( act = lx->if_t100_message~t100key-msgno exp = '006' ).
    ENDTRY.
  ENDMETHOD.

  METHOD key_read_quotes_value.
    DATA(lv_clause) = mo_cut->key_condition(
      is_request = ms_request
      it_keys    = VALUE #( ( name = `MANDT` value = sy-mandt )
                            ( name = `CARRID` value = `L'H` ) ) ).
    cl_abap_unit_assert=>assert_equals(
      act = lv_clause exp = |CARRID = 'L''H'| ).
    DATA(ls_result) = mo_cut->select_by_key(
      is_request = ms_request
      it_keys    = VALUE #( ( name = `MANDT` value = sy-mandt )
                            ( name = `CARRID` value = `LH` ) ) ).
    cl_abap_unit_assert=>assert_equals( act = ls_result-row_count exp = 1 ).
    " Another client's key does not exist for this caller.
    TRY.
        mo_cut->key_condition(
          is_request = ms_request
          it_keys    = VALUE #( ( name = `MANDT` value = COND #( WHEN sy-mandt = '999' THEN `998` ELSE `999` ) )
                                ( name = `CARRID` value = `LH` ) ) ).
        cl_abap_unit_assert=>fail( 'another client must be refused' ).
      CATCH zcx_agent_data INTO DATA(lx).
        cl_abap_unit_assert=>assert_equals( act = lx->if_t100_message~t100key-msgno exp = '007' ).
    ENDTRY.
  ENDMETHOD.

  METHOD key_read_not_found.
    TRY.
        mo_cut->select_by_key(
          is_request = ms_request
          it_keys    = VALUE #( ( name = `MANDT` value = sy-mandt )
                                ( name = `CARRID` value = `XX` ) ) ).
        cl_abap_unit_assert=>fail( 'a missing row must be refused' ).
      CATCH zcx_agent_data INTO DATA(lx).
        cl_abap_unit_assert=>assert_equals( act = lx->if_t100_message~t100key-msgno exp = '007' ).
    ENDTRY.
  ENDMETHOD.

  METHOD key_read_missing_key.
    TRY.
        mo_cut->key_condition( is_request = ms_request
                               it_keys    = VALUE #( ( name = `MANDT` value = sy-mandt ) ) ).
        cl_abap_unit_assert=>fail( 'a missing key value must be refused' ).
      CATCH zcx_agent_data INTO DATA(lx).
        cl_abap_unit_assert=>assert_equals( act = lx->if_t100_message~t100key-msgno exp = '009' ).
    ENDTRY.
  ENDMETHOD.

ENDCLASS.
