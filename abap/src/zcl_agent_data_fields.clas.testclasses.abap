CLASS ltc_fields DEFINITION FINAL FOR TESTING
  DURATION SHORT RISK LEVEL HARMLESS.

  PRIVATE SECTION.
    METHODS char_is_string FOR TESTING.
    METHODS date_is_datetime FOR TESTING.
    METHODS packed_is_decimal FOR TESTING.
    METHODS int_is_int32 FOR TESTING.
    METHODS deep_is_unsupported FOR TESTING.
    METHODS all_fields_with_keys FOR TESTING RAISING cx_static_check.
    METHODS rules_restrict_keep_keys FOR TESTING RAISING cx_static_check.
    METHODS unknown_structure_refused FOR TESTING.
ENDCLASS.


CLASS ltc_fields IMPLEMENTATION.

  METHOD char_is_string.
    DATA(ls) = zcl_agent_data_fields=>edm_for( VALUE #( fieldname = 'A' inttype = 'C' leng = 3 keyflag = abap_true ) ).
    cl_abap_unit_assert=>assert_equals( act = ls-edm_type exp = zcl_agent_data_fields=>c_edm-string ).
    cl_abap_unit_assert=>assert_equals( act = ls-max_length exp = 3 ).
    cl_abap_unit_assert=>assert_equals( act = ls-is_key exp = abap_true ).
  ENDMETHOD.

  METHOD date_is_datetime.
    DATA(ls) = zcl_agent_data_fields=>edm_for( VALUE #( fieldname = 'A' inttype = 'D' leng = 8 ) ).
    cl_abap_unit_assert=>assert_equals( act = ls-edm_type exp = zcl_agent_data_fields=>c_edm-datetime ).
  ENDMETHOD.

  METHOD packed_is_decimal.
    DATA(ls) = zcl_agent_data_fields=>edm_for( VALUE #( fieldname = 'A' inttype = 'P' leng = 15 decimals = 2 ) ).
    cl_abap_unit_assert=>assert_equals( act = ls-edm_type exp = zcl_agent_data_fields=>c_edm-decimal ).
    cl_abap_unit_assert=>assert_equals( act = ls-precision exp = 15 ).
    cl_abap_unit_assert=>assert_equals( act = ls-scale exp = 2 ).
  ENDMETHOD.

  METHOD int_is_int32.
    DATA(ls) = zcl_agent_data_fields=>edm_for( VALUE #( fieldname = 'A' inttype = 'I' ) ).
    cl_abap_unit_assert=>assert_equals( act = ls-edm_type exp = zcl_agent_data_fields=>c_edm-int32 ).
  ENDMETHOD.

  METHOD deep_is_unsupported.
    DATA(ls) = zcl_agent_data_fields=>edm_for( VALUE #( fieldname = 'A' inttype = 'h' ) ).
    cl_abap_unit_assert=>assert_initial( ls-edm_type ).
  ENDMETHOD.

  METHOD all_fields_with_keys.
    DATA(lt) = NEW zcl_agent_data_fields( )->describe( 'SCARR' ).
    cl_abap_unit_assert=>assert_true( xsdbool( line_exists( lt[ fieldname = 'MANDT' is_key = abap_true is_client = abap_true ] ) ) ).
    cl_abap_unit_assert=>assert_true( xsdbool( line_exists( lt[ fieldname = 'CARRID' is_key = abap_true is_client = abap_false ] ) ) ).
    cl_abap_unit_assert=>assert_true( xsdbool( line_exists( lt[ fieldname = 'CARRNAME' is_key = abap_false ] ) ) ).
    cl_abap_unit_assert=>assert_not_initial( lt[ fieldname = 'CARRNAME' ]-label ).
    " T000 is cross-client: its MANDT is an ordinary key, usable in a WHERE clause.
    DATA(lt_t000) = NEW zcl_agent_data_fields( )->describe( 'T000' ).
    cl_abap_unit_assert=>assert_true( xsdbool( line_exists( lt_t000[ fieldname = 'MANDT' is_key = abap_true is_client = abap_false ] ) ) ).
  ENDMETHOD.

  METHOD rules_restrict_keep_keys.
    DATA(lt) = NEW zcl_agent_data_fields( )->describe(
      iv_structure = 'SCARR'
      it_rules     = VALUE #( ( object_name = 'SCARR' fieldname = 'CARRNAME' exposed = abap_true field_label = 'Airline' )
                              ( object_name = 'SCARR' fieldname = 'URL'      exposed = abap_false ) ) ).
    cl_abap_unit_assert=>assert_equals( act = lines( lt ) exp = 3 ).
    cl_abap_unit_assert=>assert_equals( act = lt[ fieldname = 'CARRNAME' ]-label exp = 'Airline' ).
    cl_abap_unit_assert=>assert_false( xsdbool( line_exists( lt[ fieldname = 'URL' ] ) ) ).
  ENDMETHOD.

  METHOD unknown_structure_refused.
    TRY.
        NEW zcl_agent_data_fields( )->describe( 'ZAGENT_NO_SUCH_THING' ).
        cl_abap_unit_assert=>fail( 'unknown structure must be refused' ).
      CATCH zcx_agent_data INTO DATA(lx).
        cl_abap_unit_assert=>assert_equals( act = lx->if_t100_message~t100key-msgno exp = '010' ).
    ENDTRY.
  ENDMETHOD.

ENDCLASS.
