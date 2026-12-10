CLASS ltd_auth DEFINITION FINAL FOR TESTING.
  PUBLIC SECTION.
    INTERFACES zif_agent_data_auth.
    DATA mv_allow TYPE abap_bool VALUE abap_true.
    DATA mv_checked_read TYPE string.
    DATA mv_checked_call TYPE string.
ENDCLASS.


CLASS ltd_auth IMPLEMENTATION.

  METHOD zif_agent_data_auth~may_read.
    mv_checked_read = iv_object_name.
    rv_allowed = mv_allow.
  ENDMETHOD.

  METHOD zif_agent_data_auth~may_call.
    mv_checked_call = iv_function_name.
    rv_allowed = mv_allow.
  ENDMETHOD.

ENDCLASS.


CLASS ltc_service DEFINITION FINAL FOR TESTING
  DURATION SHORT RISK LEVEL HARMLESS.

  PRIVATE SECTION.
    CLASS-DATA go_env TYPE REF TO if_osql_test_environment.
    DATA mo_auth TYPE REF TO ltd_auth.
    DATA mo_cut TYPE REF TO zcl_agent_data_service.

    CLASS-METHODS class_setup.
    CLASS-METHODS class_teardown.
    METHODS setup.
    METHODS logged RETURNING VALUE(rs_log) TYPE zagent_data_log.

    METHODS read_is_logged FOR TESTING RAISING cx_static_check.
    METHODS read_is_capped_by_object FOR TESTING RAISING cx_static_check.
    METHODS denied_read_is_logged FOR TESTING.
    METHODS unknown_set_is_logged FOR TESTING.
    METHODS hidden_field_is_refused FOR TESTING.
    METHODS entity_by_key FOR TESTING RAISING cx_static_check.
    METHODS denied_entity_is_logged FOR TESTING.
    METHODS function_call_is_logged FOR TESTING RAISING cx_static_check.
    METHODS denied_function_is_logged FOR TESTING.
    METHODS table_is_not_a_function FOR TESTING.
ENDCLASS.


CLASS ltc_service IMPLEMENTATION.

  METHOD class_setup.
    go_env = cl_osql_test_environment=>create(
      i_dependency_list = VALUE #( ( 'ZAGENT_DATA_OBJ' ) ( 'ZAGENT_DATA_FLD' ) ( 'ZAGENT_DATA_LOG' ) ( 'SCARR' ) ) ).
  ENDMETHOD.

  METHOD class_teardown.
    go_env->destroy( ).
  ENDMETHOD.

  METHOD setup.
    go_env->clear_doubles( ).
    DATA lt_obj TYPE STANDARD TABLE OF zagent_data_obj WITH EMPTY KEY.
    lt_obj = VALUE #(
      ( object_name = 'SCARR' object_type = 'TABL' enabled = abap_true max_rows = 2 )
      ( object_name = 'MONTH_NAMES_GET' object_type = 'FUNC' enabled = abap_true ) ).
    go_env->insert_test_data( lt_obj ).
    DATA lt_fld TYPE STANDARD TABLE OF zagent_data_fld WITH EMPTY KEY.
    lt_fld = VALUE #( ( object_name = 'SCARR' fieldname = 'CARRNAME' exposed = abap_true )
                      ( object_name = 'SCARR' fieldname = 'CURRCODE' exposed = abap_true ) ).
    go_env->insert_test_data( lt_fld ).
    DATA lt_scarr TYPE STANDARD TABLE OF scarr WITH EMPTY KEY.
    lt_scarr = VALUE #( ( carrid = 'AA' carrname = 'American' currcode = 'USD' )
                        ( carrid = 'LH' carrname = 'Lufthansa' currcode = 'EUR' )
                        ( carrid = 'SN' carrname = 'Brussels' currcode = 'EUR' ) ).
    go_env->insert_test_data( lt_scarr ).
    mo_auth = NEW #( ).
    mo_cut = NEW #( io_auth = mo_auth ).
  ENDMETHOD.

  METHOD logged.
    SELECT * FROM zagent_data_log INTO TABLE @DATA(lt_log).
    cl_abap_unit_assert=>assert_equals( act = lines( lt_log ) exp = 1 msg = 'exactly one log row' ).
    rs_log = lt_log[ 1 ].
  ENDMETHOD.

  METHOD read_is_logged.
    DATA(ls_result) = mo_cut->read_set(
      iv_entity_set = 'SCARRSet'
      is_options    = VALUE #( where = `CURRCODE = 'USD'` ) ).
    cl_abap_unit_assert=>assert_equals( act = ls_result-row_count exp = 1 ).
    cl_abap_unit_assert=>assert_equals( act = mo_auth->mv_checked_read exp = `SCARR` ).
    DATA(ls_log) = logged( ).
    cl_abap_unit_assert=>assert_equals( act = ls_log-object_name exp = 'SCARR' ).
    cl_abap_unit_assert=>assert_equals( act = ls_log-operation exp = 'QUERY' ).
    cl_abap_unit_assert=>assert_equals( act = ls_log-row_count exp = 1 ).
    cl_abap_unit_assert=>assert_equals( act = ls_log-filter_text exp = `CURRCODE = 'USD'` ).
  ENDMETHOD.

  METHOD read_is_capped_by_object.
    DATA(ls_result) = mo_cut->read_set(
      iv_entity_set = 'SCARRSet'
      is_options    = VALUE #( top = 100 with_count = abap_true ) ).
    cl_abap_unit_assert=>assert_equals( act = ls_result-row_count exp = 2 ).
    cl_abap_unit_assert=>assert_equals( act = ls_result-count exp = 3 ).
  ENDMETHOD.

  METHOD denied_read_is_logged.
    mo_auth->mv_allow = abap_false.
    TRY.
        mo_cut->read_set( 'SCARRSet' ).
        cl_abap_unit_assert=>fail( 'a denied read must be refused' ).
      CATCH zcx_agent_data INTO DATA(lx).
        cl_abap_unit_assert=>assert_equals( act = lx->if_t100_message~t100key-msgno exp = '002' ).
    ENDTRY.
    DATA(ls_log) = logged( ).
    cl_abap_unit_assert=>assert_equals( act = ls_log-operation exp = 'DENIED' ).
    cl_abap_unit_assert=>assert_equals( act = ls_log-object_name exp = 'SCARR' ).
  ENDMETHOD.

  METHOD unknown_set_is_logged.
    TRY.
        mo_cut->read_set( 'NOPESet' ).
        cl_abap_unit_assert=>fail( 'an unknown set must be refused' ).
      CATCH zcx_agent_data INTO DATA(lx).
        cl_abap_unit_assert=>assert_equals( act = lx->if_t100_message~t100key-msgno exp = '011' ).
    ENDTRY.
    cl_abap_unit_assert=>assert_equals( act = logged( )-operation exp = 'ERROR' ).
    cl_abap_unit_assert=>assert_initial( mo_auth->mv_checked_read ).
  ENDMETHOD.

  METHOD hidden_field_is_refused.
    TRY.
        mo_cut->read_set( iv_entity_set = 'SCARRSet'
                          is_options    = VALUE #( select = VALUE #( ( `URL` ) ) ) ).
        cl_abap_unit_assert=>fail( 'a hidden field must be refused' ).
      CATCH zcx_agent_data INTO DATA(lx).
        cl_abap_unit_assert=>assert_equals( act = lx->if_t100_message~t100key-msgno exp = '004' ).
    ENDTRY.
    cl_abap_unit_assert=>assert_equals( act = logged( )-operation exp = 'ERROR' ).
  ENDMETHOD.

  METHOD entity_by_key.
    DATA(ls_result) = mo_cut->read_entity(
      iv_entity_set = 'SCARRSet'
      it_keys       = VALUE #( ( name = `MANDT` value = sy-mandt ) ( name = `CARRID` value = `LH` ) ) ).
    cl_abap_unit_assert=>assert_equals( act = ls_result-row_count exp = 1 ).
    cl_abap_unit_assert=>assert_equals( act = logged( )-operation exp = 'GET' ).
  ENDMETHOD.

  METHOD denied_entity_is_logged.
    mo_auth->mv_allow = abap_false.
    TRY.
        mo_cut->read_entity(
          iv_entity_set = 'SCARRSet'
          it_keys       = VALUE #( ( name = `CARRID` value = `LH` ) ) ).
        cl_abap_unit_assert=>fail( 'a denied read must be refused' ).
      CATCH zcx_agent_data INTO DATA(lx).
        cl_abap_unit_assert=>assert_equals( act = lx->if_t100_message~t100key-msgno exp = '002' ).
    ENDTRY.
    cl_abap_unit_assert=>assert_equals( act = logged( )-operation exp = 'DENIED' ).
  ENDMETHOD.

  METHOD function_call_is_logged.
    DATA(lr) = mo_cut->call_function(
      iv_function_import = 'MONTH_NAMES_GET'
      it_parameters      = VALUE #( ( name = `LANGUAGE` value = `E` ) ) ).
    FIELD-SYMBOLS <lt> TYPE STANDARD TABLE.
    ASSIGN lr->* TO <lt>.
    cl_abap_unit_assert=>assert_equals( act = lines( <lt> ) exp = 12 ).
    cl_abap_unit_assert=>assert_equals( act = mo_auth->mv_checked_call exp = `MONTH_NAMES_GET` ).
    cl_abap_unit_assert=>assert_equals( act = logged( )-operation exp = 'CALL' ).
  ENDMETHOD.

  METHOD denied_function_is_logged.
    mo_auth->mv_allow = abap_false.
    TRY.
        mo_cut->call_function( 'MONTH_NAMES_GET' ).
        cl_abap_unit_assert=>fail( 'a denied call must be refused' ).
      CATCH zcx_agent_data INTO DATA(lx).
        cl_abap_unit_assert=>assert_equals( act = lx->if_t100_message~t100key-msgno exp = '003' ).
    ENDTRY.
    cl_abap_unit_assert=>assert_equals( act = logged( )-operation exp = 'DENIED' ).
  ENDMETHOD.

  METHOD table_is_not_a_function.
    TRY.
        mo_cut->call_function( 'SCARR' ).
        cl_abap_unit_assert=>fail( 'a table is no function import' ).
      CATCH zcx_agent_data INTO DATA(lx).
        cl_abap_unit_assert=>assert_equals( act = lx->if_t100_message~t100key-msgno exp = '011' ).
    ENDTRY.
  ENDMETHOD.

ENDCLASS.
