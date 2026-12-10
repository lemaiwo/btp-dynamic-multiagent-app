CLASS ltc_function DEFINITION FINAL FOR TESTING
  DURATION SHORT RISK LEVEL HARMLESS.

  PRIVATE SECTION.
    DATA mo_cut TYPE REF TO zcl_agent_data_function.
    METHODS setup.
    METHODS table_module_maps FOR TESTING.
    METHODS unknown_module_not_mappable FOR TESTING.
    METHODS structured_import_refused FOR TESTING.
    METHODS optional_structure_ignored FOR TESTING.
    METHODS mandatory_changing_refused FOR TESTING.
    METHODS no_result_refused FOR TESTING.
    METHODS two_tables_use_flat_outputs FOR TESTING.
    METHODS untyped_output_left_out FOR TESTING.
    METHODS call_returns_the_table FOR TESTING RAISING cx_static_check.
    METHODS call_returns_flat_outputs FOR TESTING RAISING cx_static_check.
    METHODS unknown_parameter_refused FOR TESTING.
    METHODS missing_mandatory_refused FOR TESTING.
ENDCLASS.


CLASS ltc_function IMPLEMENTATION.

  METHOD setup.
    mo_cut = NEW #( ).
  ENDMETHOD.

  METHOD table_module_maps.
    DATA(ls) = mo_cut->signature( 'month_names_get' ).
    cl_abap_unit_assert=>assert_true( ls-mappable ).
    cl_abap_unit_assert=>assert_equals( act = ls-table_param exp = `MONTH_NAMES` ).
    cl_abap_unit_assert=>assert_equals( act = ls-line_structure exp = `T247` ).
    cl_abap_unit_assert=>assert_initial( ls-outputs ).
    cl_abap_unit_assert=>assert_equals( act = lines( ls-inputs ) exp = 1 ).
    cl_abap_unit_assert=>assert_equals( act = ls-inputs[ 1 ]-name exp = `LANGUAGE` ).
    cl_abap_unit_assert=>assert_equals( act = ls-inputs[ 1 ]-field-rollname exp = 'SYST_LANGU' ).
    cl_abap_unit_assert=>assert_true( ls-inputs[ 1 ]-optional ).
    cl_abap_unit_assert=>assert_equals( act = ls-exceptions[ 1 ] exp = `MONTH_NAMES_NOT_FOUND` ).
  ENDMETHOD.

  METHOD unknown_module_not_mappable.
    DATA(ls) = mo_cut->signature( 'ZAGENT_NO_SUCH_MODULE' ).
    cl_abap_unit_assert=>assert_false( ls-mappable ).
    cl_abap_unit_assert=>assert_not_initial( ls-reason ).
  ENDMETHOD.

  METHOD structured_import_refused.
    DATA(ls) = mo_cut->map_parameters(
      iv_function = 'Z_X'
      it_rows     = VALUE #( ( parameter = 'IS_DATA' paramtype = 'I' structure = 'T247' )
                             ( parameter = 'EV_RC' paramtype = 'E' structure = 'SY-SUBRC' ) ) ).
    cl_abap_unit_assert=>assert_false( ls-mappable ).
    cl_abap_unit_assert=>assert_equals( act = ls-reason exp = `importing parameter IS_DATA is not flat` ).
  ENDMETHOD.

  METHOD optional_structure_ignored.
    DATA(ls) = mo_cut->map_parameters(
      iv_function = 'Z_X'
      it_rows     = VALUE #( ( parameter = 'IS_DATA' paramtype = 'I' structure = 'T247' optional = abap_true )
                             ( parameter = 'EV_RC' paramtype = 'E' structure = 'SY-SUBRC' ) ) ).
    cl_abap_unit_assert=>assert_true( ls-mappable ).
    cl_abap_unit_assert=>assert_initial( ls-inputs ).
    cl_abap_unit_assert=>assert_equals( act = lines( ls-outputs ) exp = 1 ).
  ENDMETHOD.

  METHOD mandatory_changing_refused.
    DATA(ls) = mo_cut->map_parameters(
      iv_function = 'Z_X'
      it_rows     = VALUE #( ( parameter = 'CV_X' paramtype = 'C' structure = 'SY-SUBRC' )
                             ( parameter = 'EV_RC' paramtype = 'E' structure = 'SY-SUBRC' ) ) ).
    cl_abap_unit_assert=>assert_false( ls-mappable ).
  ENDMETHOD.

  METHOD no_result_refused.
    DATA(ls) = mo_cut->map_parameters(
      iv_function = 'Z_X'
      it_rows     = VALUE #( ( parameter = 'IV_X' paramtype = 'I' structure = 'SY-SUBRC' ) ) ).
    cl_abap_unit_assert=>assert_false( ls-mappable ).
  ENDMETHOD.

  METHOD two_tables_use_flat_outputs.
    DATA(ls) = mo_cut->map_parameters(
      iv_function = 'Z_X'
      it_rows     = VALUE #( ( parameter = 'T_A' paramtype = 'T' structure = 'T247' )
                             ( parameter = 'T_B' paramtype = 'T' structure = 'T247' )
                             ( parameter = 'EV_RC' paramtype = 'E' structure = 'SY-SUBRC' ) ) ).
    cl_abap_unit_assert=>assert_true( ls-mappable ).
    cl_abap_unit_assert=>assert_initial( ls-table_param ).
    cl_abap_unit_assert=>assert_equals( act = lines( ls-outputs ) exp = 1 ).
  ENDMETHOD.

  METHOD untyped_output_left_out.
    DATA(ls) = mo_cut->signature( 'TH_USER_INFO' ).
    cl_abap_unit_assert=>assert_true( ls-mappable ).
    cl_abap_unit_assert=>assert_false( xsdbool( line_exists( ls-outputs[ name = `TERMINAL` ] ) ) ).
    cl_abap_unit_assert=>assert_true( xsdbool( line_exists( ls-outputs[ name = `RC` ] ) ) ).
  ENDMETHOD.

  METHOD call_returns_the_table.
    DATA(lr) = mo_cut->call( is_signature  = mo_cut->signature( 'MONTH_NAMES_GET' )
                             it_parameters = VALUE #( ( name = `LANGUAGE` value = `E` ) ) ).
    FIELD-SYMBOLS <lt> TYPE STANDARD TABLE.
    ASSIGN lr->* TO <lt>.
    cl_abap_unit_assert=>assert_equals( act = lines( <lt> ) exp = 12 ).
  ENDMETHOD.

  METHOD call_returns_flat_outputs.
    DATA(lr) = mo_cut->call( is_signature  = mo_cut->signature( 'TH_USER_INFO' )
                             it_parameters = VALUE #( ) ).
    FIELD-SYMBOLS <ls> TYPE any.
    FIELD-SYMBOLS <lv> TYPE any.
    ASSIGN lr->* TO <ls>.
    ASSIGN COMPONENT `RC` OF STRUCTURE <ls> TO <lv>.
    cl_abap_unit_assert=>assert_subrc( exp = 0 ).
  ENDMETHOD.

  METHOD unknown_parameter_refused.
    TRY.
        mo_cut->call( is_signature  = mo_cut->signature( 'MONTH_NAMES_GET' )
                      it_parameters = VALUE #( ( name = `NOPE` value = `X` ) ) ).
        cl_abap_unit_assert=>fail( 'an unknown parameter must be refused' ).
      CATCH zcx_agent_data INTO DATA(lx).
        cl_abap_unit_assert=>assert_equals( act = lx->if_t100_message~t100key-msgno exp = '009' ).
    ENDTRY.
  ENDMETHOD.

  METHOD missing_mandatory_refused.
    DATA(ls) = mo_cut->map_parameters(
      iv_function = 'MONTH_NAMES_GET'
      it_rows     = VALUE #( ( parameter = 'IV_X' paramtype = 'I' structure = 'SY-SUBRC' )
                             ( parameter = 'EV_RC' paramtype = 'E' structure = 'SY-SUBRC' ) ) ).
    TRY.
        mo_cut->call( is_signature = ls it_parameters = VALUE #( ) ).
        cl_abap_unit_assert=>fail( 'a missing mandatory parameter must be refused' ).
      CATCH zcx_agent_data INTO DATA(lx).
        cl_abap_unit_assert=>assert_equals( act = lx->if_t100_message~t100key-msgno exp = '009' ).
    ENDTRY.
  ENDMETHOD.

ENDCLASS.
