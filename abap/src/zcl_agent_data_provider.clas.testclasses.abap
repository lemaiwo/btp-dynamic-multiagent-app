CLASS ltd_auth DEFINITION FINAL.
  PUBLIC SECTION.
    INTERFACES zif_agent_data_auth.
    DATA mv_allow TYPE abap_bool VALUE abap_true.
ENDCLASS.


CLASS ltd_auth IMPLEMENTATION.

  METHOD zif_agent_data_auth~may_read.
    rv_allowed = mv_allow.
  ENDMETHOD.

  METHOD zif_agent_data_auth~may_call.
    rv_allowed = mv_allow.
  ENDMETHOD.

ENDCLASS.


CLASS ltc_provider DEFINITION FINAL FOR TESTING
  DURATION SHORT RISK LEVEL HARMLESS.

  PRIVATE SECTION.
    CLASS-DATA go_env TYPE REF TO if_osql_test_environment.
    DATA mo_auth TYPE REF TO ltd_auth.
    DATA mo_cut TYPE REF TO zcl_agent_data_provider.

    CLASS-METHODS class_setup.
    CLASS-METHODS class_teardown.
    METHODS setup.
    METHODS set_context
      IMPORTING iv_where         TYPE string
                iv_top           TYPE string
      RETURNING VALUE(ro_result) TYPE REF TO /iwbep/if_mgw_req_entityset
      RAISING   cx_static_check.

    METHODS set_maps_the_request FOR TESTING RAISING cx_static_check.
    METHODS denied_set_answers_403 FOR TESTING RAISING cx_static_check.
    METHODS unknown_set_answers_404 FOR TESTING RAISING cx_static_check.
    METHODS entity_by_key FOR TESTING RAISING cx_static_check.
    METHODS action_calls_the_module FOR TESTING RAISING cx_static_check.
ENDCLASS.


CLASS ltc_provider IMPLEMENTATION.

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
      ( object_name = 'SCARR' object_type = 'TABL' enabled = abap_true )
      ( object_name = 'MONTH_NAMES_GET' object_type = 'FUNC' enabled = abap_true ) ).
    go_env->insert_test_data( lt_obj ).
    DATA lt_scarr TYPE STANDARD TABLE OF scarr WITH EMPTY KEY.
    lt_scarr = VALUE #( ( carrid = 'AA' carrname = 'American' currcode = 'USD' )
                        ( carrid = 'LH' carrname = 'Lufthansa' currcode = 'EUR' )
                        ( carrid = 'SN' carrname = 'Brussels' currcode = 'EUR' ) ).
    go_env->insert_test_data( lt_scarr ).
    mo_auth = NEW #( ).
    mo_cut = NEW #( io_service = NEW zcl_agent_data_service( io_auth = mo_auth ) ).
  ENDMETHOD.

  METHOD set_context.
    ro_result ?= cl_abap_testdouble=>create( '/IWBEP/IF_MGW_REQ_ENTITYSET' ).
    cl_abap_testdouble=>configure_call( ro_result )->returning( iv_where ).
    ro_result->get_osql_where_clause_convert( ).
    cl_abap_testdouble=>configure_call( ro_result )->returning( iv_top ).
    ro_result->get_top( ).
    DATA lt_select TYPE /iwbep/t_mgw_tech_field_names.
    lt_select = VALUE #( ( 'CARRNAME' ) ).
    cl_abap_testdouble=>configure_call( ro_result )->returning( lt_select ).
    ro_result->get_select( ).
    DATA lt_order TYPE /iwbep/t_mgw_tech_order.
    lt_order = VALUE #( ( property = 'CARRID' order = 'desc' ) ).
    cl_abap_testdouble=>configure_call( ro_result )->returning( lt_order ).
    ro_result->get_orderby( ).
    cl_abap_testdouble=>configure_call( ro_result )->returning( abap_true ).
    ro_result->has_inlinecount( ).
  ENDMETHOD.

  METHOD set_maps_the_request.
    DATA lr_data TYPE REF TO data.
    DATA ls_context TYPE /iwbep/if_mgw_appl_srv_runtime=>ty_s_mgw_response_context.
    FIELD-SYMBOLS <lt> TYPE STANDARD TABLE.
    DATA lt_rows TYPE STANDARD TABLE OF scarr WITH EMPTY KEY.

    mo_cut->read_set(
      EXPORTING iv_entity_set_name      = 'SCARRSet'
                io_tech_request_context = set_context( iv_where = `CURRCODE = 'EUR'` iv_top = `1` )
      IMPORTING er_entityset            = lr_data
                es_response_context     = ls_context ).

    cl_abap_unit_assert=>assert_bound( lr_data ).
    ASSIGN lr_data->* TO <lt>.
    lt_rows = <lt>.
    cl_abap_unit_assert=>assert_equals( act = lines( lt_rows ) exp = 1 ).
    cl_abap_unit_assert=>assert_equals( act = lt_rows[ 1 ]-carrid exp = 'SN' ).
    cl_abap_unit_assert=>assert_equals( act = lt_rows[ 1 ]-carrname exp = 'Brussels' ).
    " Not selected, so not read.
    cl_abap_unit_assert=>assert_initial( lt_rows[ 1 ]-currcode ).
    cl_abap_unit_assert=>assert_equals( act = ls_context-inlinecount exp = `2` ).
  ENDMETHOD.

  METHOD denied_set_answers_403.
    mo_auth->mv_allow = abap_false.
    TRY.
        mo_cut->read_set(
          iv_entity_set_name      = 'SCARRSet'
          io_tech_request_context = set_context( iv_where = `` iv_top = `` ) ).
        cl_abap_unit_assert=>fail( 'a denied read must be refused' ).
      CATCH /iwbep/cx_mgw_busi_exception INTO DATA(lx).
        cl_abap_unit_assert=>assert_equals( act = lx->http_status_code exp = '403' ).
        cl_abap_unit_assert=>assert_char_cp( act = lx->get_text( ) exp = '*SCARR*' ).
    ENDTRY.
  ENDMETHOD.

  METHOD unknown_set_answers_404.
    TRY.
        mo_cut->read_set(
          iv_entity_set_name      = 'NOPESet'
          io_tech_request_context = set_context( iv_where = `` iv_top = `` ) ).
        cl_abap_unit_assert=>fail( 'an unknown set must be refused' ).
      CATCH /iwbep/cx_mgw_busi_exception INTO DATA(lx).
        cl_abap_unit_assert=>assert_equals( act = lx->http_status_code exp = '404' ).
    ENDTRY.
  ENDMETHOD.

  METHOD entity_by_key.
    DATA lo_context TYPE REF TO /iwbep/if_mgw_req_entity.
    DATA lr_data TYPE REF TO data.
    DATA lt_keys TYPE /iwbep/t_mgw_tech_pairs.
    FIELD-SYMBOLS <ls> TYPE scarr.

    lo_context ?= cl_abap_testdouble=>create( '/IWBEP/IF_MGW_REQ_ENTITY' ).
    lt_keys = VALUE #( ( name = 'MANDT' value = sy-mandt ) ( name = 'CARRID' value = 'LH' ) ).
    cl_abap_testdouble=>configure_call( lo_context )->returning( lt_keys ).
    lo_context->get_keys( ).

    mo_cut->read_entity(
      EXPORTING iv_entity_set_name      = 'SCARRSet'
                io_tech_request_context = lo_context
      IMPORTING er_entity               = lr_data ).

    cl_abap_unit_assert=>assert_bound( lr_data ).
    ASSIGN lr_data->* TO <ls>.
    cl_abap_unit_assert=>assert_equals( act = <ls>-carrname exp = 'Lufthansa' ).
  ENDMETHOD.

  METHOD action_calls_the_module.
    DATA lr_data TYPE REF TO data.
    FIELD-SYMBOLS <lt> TYPE STANDARD TABLE.
    mo_cut->call_function(
      EXPORTING iv_action_name = 'MONTH_NAMES_GET'
                it_parameter   = VALUE #( ( name = 'LANGUAGE' value = 'E' ) )
      IMPORTING er_data        = lr_data ).
    cl_abap_unit_assert=>assert_bound( lr_data ).
    ASSIGN lr_data->* TO <lt>.
    cl_abap_unit_assert=>assert_equals( act = lines( <lt> ) exp = 12 ).
  ENDMETHOD.

ENDCLASS.
